"""
DVD Metadata Cache Module
Handles caching of DVD metadata, artwork, and WMC XML generation
"""

import os
import json
import logging
import requests
import shutil
from pathlib import Path
from typing import Optional, Dict, Any
import sqlite3
from datetime import datetime

logger = logging.getLogger(__name__)

# Cache directories
CACHE_DIR = Path("cache")
ART_CACHE_DIR = CACHE_DIR / "art"
DVD_CACHE_DIR = CACHE_DIR / "dvd"
DATABASE_PATH = CACHE_DIR / "metadata.db"

# WMC on-disk cache paths — these mirror what Media Center writes locally.
# Our server populates them so WMC can find cached XML/art without re-fetching.
WMC_DVD_INFO_CACHE_DIR = Path(r"C:\ProgramData\YAMMM\DvdInfoCache")
WMC_ART_CACHE_DIR = Path(r"C:\ProgramData\YAMMM\DvdCoverCache")


def init_cache_directories():
    """Initialize cache directory structure"""
    try:
        CACHE_DIR.mkdir(exist_ok=True)
        ART_CACHE_DIR.mkdir(exist_ok=True)
        DVD_CACHE_DIR.mkdir(exist_ok=True)
        WMC_DVD_INFO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        WMC_ART_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        logger.info(f"Cache directories initialized at {CACHE_DIR}")
    except Exception as e:
        logger.error(f"Failed to initialize cache directories: {e}")
        raise


def generate_wmc_xml(metadata: Dict[str, Any], dvdid: str) -> str:
    """
    Generate Windows Media Center compatible XML metadata.
    Output matches confirmed WMC MDR-DVD cache files exactly.

    Args:
        metadata: Dictionary containing movie metadata
        dvdid: DVD identifier (used as <DvdId> value)

    Returns:
        XML string formatted for WMC
    """
    try:
        # --- Extract fields ---
        title = metadata.get('title', 'Unknown')
        year = str(metadata.get('year', ''))
        runtime = metadata.get('runtime', 0)
        genres = metadata.get('genres', [])
        director = metadata.get('director', '')
        cast = metadata.get('cast', [])
        synopsis = metadata.get('synopsis', '') or metadata.get('plot', '')
        imdb_id = metadata.get('imdb_id', '')
        mpaa_rating = metadata.get('mpaa_rating', '')
        omdb_data = metadata.get('omdb_data', {})
        studio = omdb_data.get('Production', '') if omdb_data else ''
        reviews = metadata.get('reviews', []) or []

        # --- WMC uses semicolons as separators, not commas ---
        genres_str = "; ".join(genres) if genres else ""
        cast_str = "; ".join(cast) if cast else ""

        # --- Cover art: just the filename, not a URL ---
        # WMC expects filenames for large/small variants.
        cover_large_filename = f"large_mcm_id__{imdb_id}.jpg" if imdb_id else ""
        cover_small_filename = f"small_mcm_id__{imdb_id}.jpg" if imdb_id else ""

        # --- Release date: "YYYY MM DD" space-separated ---
        # We reliably have the year; default month/day to 01
        release_date_str = f"{year} 01 01" if year else ""

        # --- Runtime as plain integer string ---
        runtime_str = str(runtime) if runtime else ""

        # ---------------------------------------------------------------
        # Build XML — byte-for-byte match to confirmed WMC cache schema:
        #
        #   <METADATA xmlns:xsi="..." xmlns:xsd="...">
        #     <MDR-DVD>
        #       version, dvdTitle, studio, leadPerformer, director,
        #       MPAARating, releaseDate, genre,
        #       largeCoverParams, smallCoverParams,
        #       dataProvider, duration,
        #       <title>
        #         titleNum, titleTitle, studio, director,
        #         leadPerformer, MPAARating, genre, synopsis
        #       </title>
        #       <reviews>
        #         <review>...</review>
        #       </reviews>
        #     </MDR-DVD>
        #     <DvdId>...</DvdId>
        #   </METADATA>
        # ---------------------------------------------------------------

        x = []  # xml_parts

        x.append('<?xml version="1.0"?>')
        x.append('<METADATA xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
                 ' xmlns:xsd="http://www.w3.org/2001/XMLSchema">')
        x.append('  <MDR-DVD>')

        # --- Disc-level fields ---
        x.append('    <version>5.0</version>')
        x.append(f'    <dvdTitle>{escape_xml(title)}</dvdTitle>')

        if studio:
            x.append(f'    <studio>{escape_xml(studio)}</studio>')
        if cast_str:
            x.append(f'    <leadPerformer>{escape_xml(cast_str)}</leadPerformer>')
        if director:
            x.append(f'    <director>{escape_xml(director)}</director>')
        if mpaa_rating:
            x.append(f'    <MPAARating>{escape_xml(mpaa_rating)}</MPAARating>')
        if release_date_str:
            x.append(f'    <releaseDate>{escape_xml(release_date_str)}</releaseDate>')
        if genres_str:
            x.append(f'    <genre>{escape_xml(genres_str)}</genre>')

        # Cover art — filename only (confirmed format)
        if cover_large_filename:
            x.append(f'    <largeCoverParams>{escape_xml(cover_large_filename)}</largeCoverParams>')
        if cover_small_filename:
            x.append(f'    <smallCoverParams>{escape_xml(cover_small_filename)}</smallCoverParams>')

        x.append('    <dataProvider>DVDMetadataServer</dataProvider>')

        if runtime_str:
            x.append(f'    <duration>{escape_xml(runtime_str)}</duration>')

        # --- <title> block: duplicates studio/director/cast, adds synopsis ---
        x.append('    <title>')
        x.append('      <titleNum>1</titleNum>')
        x.append(f'      <titleTitle>{escape_xml(title)}</titleTitle>')

        if studio:
            x.append(f'      <studio>{escape_xml(studio)}</studio>')
        if director:
            x.append(f'      <director>{escape_xml(director)}</director>')
        if cast_str:
            x.append(f'      <leadPerformer>{escape_xml(cast_str)}</leadPerformer>')
        if mpaa_rating:
            x.append(f'      <MPAARating>{escape_xml(mpaa_rating)}</MPAARating>')
        if genres_str:
            x.append(f'      <genre>{escape_xml(genres_str)}</genre>')
        if synopsis:
            x.append(f'      <synopsis>{escape_xml(synopsis)}</synopsis>')

        x.append('    </title>')

        if reviews:
            x.append('    <reviews>')
            # Limit reviews to avoid overly long XML and keep use fair
            for review in reviews[:5]:
                source = review.get('source', '') or 'User Review'
                author = review.get('author', '') or 'Anonymous'
                rating = review.get('rating', '')
                text = review.get('content', '') or review.get('text', '')
                text = truncate_review_text(text)

                x.append('      <review>')
                x.append(f'        <source>{escape_xml(source)}</source>')
                x.append(f'        <author>{escape_xml(author)}</author>')
                if rating not in ("", None):
                    x.append(f'        <rating>{escape_xml(rating)}</rating>')
                if text:
                    x.append(f'        <text>{escape_xml(text)}</text>')
                x.append('      </review>')
            x.append('    </reviews>')

        x.append('  </MDR-DVD>')
        x.append(f'  <DvdId>{escape_xml(dvdid)}</DvdId>')
        x.append('</METADATA>')

        xml_content = '\n'.join(x)

        # Log summary
        features = []
        if synopsis:
            features.append("synopsis")
        if mpaa_rating:
            features.append(f"rated {mpaa_rating}")
        if cover_large_filename or cover_small_filename:
            features.append("cover art")
        if reviews:
            features.append("reviews")
        logger.info(f"Generated WMC XML for {title} ({year}) - {', '.join(features) or 'basic info only'}")

        return xml_content

    except Exception as e:
        logger.error(f"Failed to generate WMC XML: {e}")
        raise


def escape_xml(text: str) -> str:
    """Escape special characters for XML"""
    if not text:
        return ""

    text = str(text)
    text = text.replace('&', '&amp;')
    text = text.replace('<', '&lt;')
    text = text.replace('>', '&gt;')
    text = text.replace('"', '&quot;')
    text = text.replace("'", '&apos;')
    return text


def truncate_review_text(text: str, max_len: int = 500) -> str:
    """
    Truncate review text to a reasonable length to avoid reproducing large
    verbatim passages. Keeps content brief and legal.
    """
    if not text:
        return ""

    text = str(text).strip()
    if len(text) <= max_len:
        return text

    # Trim and avoid cutting mid-word when possible
    trimmed = text[:max_len].rstrip()
    if " " in trimmed:
        trimmed = trimmed.rsplit(" ", 1)[0]
    return trimmed + "..."


def cache_art(metadata: Dict[str, Any], api_key: str = None) -> Optional[str]:
    """
    Cache movie artwork locally in multiple sizes for WMC

    Args:
        metadata: Movie metadata dictionary
        api_key: TMDb API key (optional, uses env if not provided)

    Returns:
        Path to cached art file or None
    """
    try:
        imdb_id = metadata.get('imdb_id')
        poster_path = metadata.get('poster_path')

        if not imdb_id:
            logger.warning("No IMDB ID in metadata, cannot cache art")
            return None

        # Generate filenames that WMC expects (multiple sizes)
        art_filenames = {
            'large': f"large_mcm_id__{imdb_id}.jpg",
            'medium': f"mcm_id__{imdb_id}.jpg",
            'small': f"small_mcm_id__{imdb_id}.jpg"
        }

        # Check if already cached (check main file)
        main_art_path = ART_CACHE_DIR / art_filenames['medium']

        def mirror_to_wmc_cache():
            """Mirror available art files into YAMMM DvdCoverCache."""
            try:
                WMC_ART_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                for fname in art_filenames.values():
                    src = ART_CACHE_DIR / fname
                    if src.exists():
                        try:
                            shutil.copy2(src, WMC_ART_CACHE_DIR / fname)
                        except Exception as copy_e:
                            logger.warning(f"Failed to mirror art to WMC cache ({fname}): {copy_e}")

                # If large/small missing, copy from medium so filenames exist
                if main_art_path.exists():
                    for size_key in ("large", "small"):
                        target = ART_CACHE_DIR / art_filenames[size_key]
                        if not target.exists():
                            try:
                                shutil.copy2(main_art_path, target)
                                shutil.copy2(main_art_path, WMC_ART_CACHE_DIR / art_filenames[size_key])
                            except Exception as copy_e:
                                logger.warning(f"Failed to backfill {size_key} art: {copy_e}")
            except Exception as e:
                logger.warning(f"Failed to mirror art to WMC cache: {e}")

        if main_art_path.exists():
            logger.info(f"Art already cached: {art_filenames['medium']}")
            mirror_to_wmc_cache()
            return str(main_art_path)

        # Download poster if available
        if poster_path:
            # Try different sizes from TMDb
            sizes_to_try = {
                'large': 'w780',  # Large poster
                'medium': 'w500',  # Medium poster (default)
                'small': 'w342'   # Small poster
            }

            # Download each size
            for size_key, tmdb_size in sizes_to_try.items():
                try:
                    poster_url = f"https://image.tmdb.org/t/p/{tmdb_size}{poster_path}"
                    logger.info(f"Downloading {size_key} poster from {poster_url}")

                    response = requests.get(poster_url, timeout=10)
                    response.raise_for_status()

                    # Save to cache
                    size_art_path = ART_CACHE_DIR / art_filenames[size_key]
                    with open(size_art_path, 'wb') as f:
                        f.write(response.content)

                    logger.info(f"Art cached successfully: {art_filenames[size_key]}")
                except Exception as e:
                    logger.warning(f"Failed to download {size_key} poster: {e}")
                    # If we fail to get a specific size, copy from another size
                    pass

            # If we got at least the medium size, success
            if main_art_path.exists():
                mirror_to_wmc_cache()
                return str(main_art_path)

            logger.warning(f"Failed to cache any poster sizes for {imdb_id}")
            return None
        else:
            logger.warning(f"No poster path available for {imdb_id}")
            return None

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to download art: {e}")
        return None
    except Exception as e:
        logger.error(f"Failed to cache art: {e}")
        return None


def cache_dvd_metadata(dvd_id: str, metadata: Dict[str, Any], db_path: Path = DATABASE_PATH):
    """
    Cache DVD metadata to database

    Args:
        dvd_id: DVD identifier
        metadata: Metadata dictionary
        db_path: Path to SQLite database
    """
    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()

        cursor.execute('''
            INSERT OR REPLACE INTO dvd_metadata
            (dvd_id, title, year, imdb_id, tmdb_id, metadata, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            dvd_id,
            metadata.get('title'),
            metadata.get('year'),
            metadata.get('imdb_id'),
            metadata.get('tmdb_id'),
            json.dumps(metadata),
            datetime.now().isoformat()
        ))

        conn.commit()
        conn.close()

        logger.info(f"Cached metadata for DVD ID: {dvd_id}")

    except sqlite3.Error as e:
        logger.error(f"Database error caching metadata: {e}")
        raise
    except Exception as e:
        logger.error(f"Failed to cache metadata: {e}")
        raise


def get_cached_metadata(dvd_id: str, db_path: Path = DATABASE_PATH) -> Optional[Dict[str, Any]]:
    """
    Get cached metadata from database

    Args:
        dvd_id: DVD identifier
        db_path: Path to SQLite database

    Returns:
        Metadata dictionary or None
    """
    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()

        cursor.execute('''
            SELECT metadata FROM dvd_metadata WHERE dvd_id = ?
        ''', (dvd_id,))

        row = cursor.fetchone()
        conn.close()

        if row:
            return json.loads(row[0])
        return None

    except sqlite3.Error as e:
        logger.error(f"Database error getting metadata: {e}")
        return None
    except Exception as e:
        logger.error(f"Failed to get cached metadata: {e}")
        return None


def get_cached_art(imdb_id: str) -> Optional[Path]:
    """
    Get cached art path by IMDB ID

    Args:
        imdb_id: IMDB identifier

    Returns:
        Path to cached art or None
    """
    try:
        art_filename = f"mcm_id__{imdb_id}.jpg"
        art_path = ART_CACHE_DIR / art_filename

        if art_path.exists():
            return art_path
        return None

    except Exception as e:
        logger.error(f"Failed to get cached art: {e}")
        return None


def get_cache_stats() -> Dict[str, Any]:
    """
    Get cache statistics

    Returns:
        Dictionary with cache statistics
    """
    try:
        stats = {
            "cache_dir": str(CACHE_DIR),
            "art_cache_dir": str(ART_CACHE_DIR),
            "dvd_cache_dir": str(DVD_CACHE_DIR),
            "database_path": str(DATABASE_PATH),
            "total_dvds": 0,
            "total_art_files": 0,
            "cache_size_mb": 0
        }

        # Count DVDs in database
        if DATABASE_PATH.exists():
            try:
                conn = sqlite3.connect(str(DATABASE_PATH))
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM dvd_metadata")
                stats["total_dvds"] = cursor.fetchone()[0]
                conn.close()
            except Exception as e:
                logger.error(f"Failed to count DVDs: {e}")

        # Count art files
        if ART_CACHE_DIR.exists():
            art_files = list(ART_CACHE_DIR.glob("*.jpg"))
            stats["total_art_files"] = len(art_files)

            # Calculate total size
            total_size = sum(f.stat().st_size for f in art_files)
            stats["cache_size_mb"] = round(total_size / (1024 * 1024), 2)

        return stats

    except Exception as e:
        logger.error(f"Failed to get cache stats: {e}")
        return {
            "error": str(e)
        }
