from fastapi import FastAPI, HTTPException, Request, BackgroundTasks, status
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from typing import Optional, Dict, Any, List
import uvicorn
import os
import json
import logging
from pathlib import Path
from datetime import datetime
import hashlib
import xml.etree.ElementTree as ET
import sqlite3
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import sys
from pydantic import BaseModel, Field
import threading
import time
import shutil
import urllib.parse

# Add project root to sys.path for absolute imports
project_root = Path(__file__).parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

# Import cache module
from cache import (
    generate_wmc_xml,
    cache_art,
    cache_dvd_metadata,
    get_cached_metadata,
    get_cached_art,
    get_cache_stats,
    init_cache_directories,
    WMC_DVD_INFO_CACHE_DIR,
    WMC_ART_CACHE_DIR
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# In-memory XML response cache — keyed by normalized DVDID
# Prevents regenerating XML on every WMC poll (WMC hammers 5-6x per second)
_xml_cache: Dict[str, tuple] = {}  # dvdid -> (xml_string, timestamp)
XML_CACHE_TTL = 300  # 5 minutes — after this WMC can refresh if needed


def get_cached_xml(dvdid: str) -> Optional[str]:
    """Return cached XML if still fresh, else None."""
    entry = _xml_cache.get(dvdid)
    if entry:
        xml, ts = entry
        if time.time() - ts < XML_CACHE_TTL:
            return xml
        else:
            del _xml_cache[dvdid]  # expired
    return None


def set_cached_xml(dvdid: str, xml: str):
    """Store XML in memory cache."""
    _xml_cache[dvdid] = (xml, time.time())


def invalidate_cached_xml(dvdid: str):
    """Remove a DVDID from the XML cache (call after update/delete)."""
    _xml_cache.pop(dvdid, None)


def _wmc_xml_filename(dvdid_raw: str) -> str:
    """
    Build WMC/YAMMM XML filename from raw DVDID.
    Example: d7040ddb|fb51148f -> d7040ddb-fb51148f.xml
    """
    safe_id = dvdid_raw.replace("|", "-")
    return f"{safe_id}.xml"


def persist_wmc_cache(dvdid_raw: str, metadata: Dict[str, Any], xml_content: str):
    """
    Persist XML and cover art into the YAMMM/WMC on-disk cache locations.
    XML goes to: C:\\ProgramData\\YAMMM\\DvdInfoCache\\{dvdid_raw with | -> -}.xml
    Cover art filenames must match largeCoverParams/smallCoverParams.
    """
    try:
        WMC_DVD_INFO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        wmc_xml_path = WMC_DVD_INFO_CACHE_DIR / _wmc_xml_filename(dvdid_raw)
        with open(wmc_xml_path, 'w', encoding='utf-8') as f:
            f.write(xml_content)
        logger.info(f"Saved XML to WMC/YAMMM cache: {wmc_xml_path}")
    except Exception as e:
        logger.warning(f"Failed to save XML to WMC/YAMMM cache: {e}")

    try:
        if metadata and metadata.get("imdb_id"):
            cache_art(metadata)
    except Exception as e:
        logger.warning(f"Failed to cache/mirror art to WMC/YAMMM: {e}")


# Favicon cache — resolved Path to the current cover art file.
# Avoids a DB query on every browser poll. Set to None on register/fix/delete.
_favicon_path: Optional[Path] = None


def invalidate_favicon_cache():
    """Call after register / fix / delete so favicon re-resolves next request."""
    global _favicon_path
    _favicon_path = None


# Configuration validation
class ConfigError(Exception):
    pass


# Configuration model
class ServerConfig(BaseModel):
    omdb_api_key: str = Field(..., description="OMDb API key")
    tmdb_api_key: str = Field(..., description="TMDb API key")
    cache_dir: Path = Field(default_factory=lambda: Path("cache"))
    art_cache_dir: Path = Field(default_factory=lambda: Path("cache") / "art")
    dvd_cache_dir: Path = Field(default_factory=lambda: Path("cache") / "dvd")
    database_path: Path = Field(default_factory=lambda: Path("cache") / "metadata.db")
    cors_origins: List[str] = Field(default=["*"], description="Allowed CORS origins")
    cors_credentials: bool = Field(default=True, description="Allow credentials for CORS")
    cors_methods: List[str] = Field(default=["*"], description="Allowed CORS methods")
    cors_headers: List[str] = Field(default=["*"], description="Allowed CORS headers")


# Load configuration
try:
    config = ServerConfig(
        omdb_api_key=os.getenv("OMDB_API_KEY", "c4f06cd7"),
        tmdb_api_key=os.getenv("TMDB_API_KEY", "aea025fe77ff4be62d56211e9cbe8694"),
        cache_dir=Path(os.getenv("CACHE_DIR", "cache")),
        art_cache_dir=Path(os.getenv("ART_CACHE_DIR", "cache/art")),
        dvd_cache_dir=Path(os.getenv("DVD_CACHE_DIR", "cache/dvd")),
        database_path=Path(os.getenv("DATABASE_PATH", "cache/metadata.db")),
        cors_origins=os.getenv("CORS_ORIGINS", "*").split(","),
        cors_credentials=os.getenv("CORS_CREDENTIALS", "true").lower() == "true",
        cors_methods=os.getenv("CORS_METHODS", "*").split(","),
        cors_headers=os.getenv("CORS_HEADERS", "*").split(",")
    )
except Exception as e:
    logger.error(f"Failed to load configuration: {e}")
    raise ConfigError(f"Configuration error: {e}")

# Initialize FastAPI app with configuration
app = FastAPI(
    title="DVD Metadata Server",
    version="1.0.0",
    description="A server for DVD metadata and art caching",
    docs_url="/api/docs",
    redoc_url="/api/redoc"
)

# Configure CORS
try:
    cors_origins = config.cors_origins
    if "*" in cors_origins:
        cors_origins = ["*"]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=config.cors_credentials,
        allow_methods=config.cors_methods,
        allow_headers=config.cors_headers,
    )
except Exception as e:
    logger.error(f"Failed to configure CORS: {e}")
    raise ConfigError(f"Invalid CORS configuration: {e}")

# Set up static files and templates
try:
    static_dir = Path(__file__).parent.parent / "static"
    if not static_dir.exists():
        logger.warning(f"Static directory not found: {static_dir}")
        static_dir = Path(__file__).parent / "static"
        static_dir.mkdir(exist_ok=True)

    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    templates = Jinja2Templates(directory=Path(__file__).parent.parent / "templates")
except Exception as e:
    logger.error(f"Failed to set up static files: {e}")
    raise ConfigError(f"Static files setup failed: {e}")

# Initialize cache directories
init_cache_directories()
# Ensure cache directories exist
config.art_cache_dir.mkdir(parents=True, exist_ok=True)
config.dvd_cache_dir.mkdir(parents=True, exist_ok=True)


# Database setup with thread-safe connection pooling
class DatabaseManager:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.local = threading.local()

    def get_connection(self):
        if not hasattr(self.local, 'connection'):
            self.local.connection = sqlite3.connect(str(self.db_path))
            self.local.connection.row_factory = sqlite3.Row
        return self.local.connection

    def init_db(self):
        try:
            conn = self.get_connection()
            cursor = conn.cursor()

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS dvd_metadata (
                    dvd_id TEXT PRIMARY KEY,
                    title TEXT,
                    year INTEGER,
                    imdb_id TEXT,
                    tmdb_id INTEGER,
                    metadata JSON,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS art_cache (
                    art_id TEXT PRIMARY KEY,
                    imdb_id TEXT,
                    file_path TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_dvd_metadata_imdb_id
                ON dvd_metadata(imdb_id)
            ''')

            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_art_cache_imdb_id
                ON art_cache(imdb_id)
            ''')

            conn.commit()
        except Exception as e:
            logger.error(f"Failed to initialize database: {e}")
            raise

    def close(self):
        if hasattr(self.local, 'connection'):
            self.local.connection.close()
            del self.local.connection


# Initialize database
db_manager = DatabaseManager(config.database_path)
db_manager.init_db()


# DVDID extraction utilities with validation
def normalize_dvdid(dvdid: str) -> str:
    """
    Normalize DVDID format - WMC sends format like '9313fa81|de52ac40'
    We'll use the first part as the primary ID
    """
    if '|' in dvdid:
        return dvdid.split('|')[0].strip()
    return dvdid.strip()


def generate_dvdid_hash(disc_path: str) -> str:
    """
    Generate DVDID hash from VIDEO_TS folder
    This is a simplified implementation - real DVDID generation is more complex
    """
    if not disc_path or not Path(disc_path).exists():
        raise ValueError("Invalid disc path provided")

    try:
        # Calculate hash based on file sizes and structure
        file_sizes = []
        for root, dirs, files in os.walk(disc_path):
            for file in files:
                if file.lower().endswith(('.vob', '.ifo', '.bup')):
                    file_path = os.path.join(root, file)
                    if Path(file_path).exists():
                        file_sizes.append(Path(file_path).stat().st_size)

        if not file_sizes:
            raise ValueError("No valid DVD files found")

        # Create hash from file sizes
        hasher = hashlib.md5()
        hasher.update(str(sorted(file_sizes)).encode('utf-8'))
        return hasher.hexdigest()
    except Exception as e:
        logger.error(f"Failed to generate DVDID: {str(e)}")
        raise ValueError(f"Failed to generate DVDID: {str(e)}")


# Metadata fetching with retry and timeout
def create_session_with_retries():
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "OPTIONS"]
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


metadata_session = create_session_with_retries()


def fetch_metadata_by_title(title: str, year: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """
    Fetch metadata from TMDb and OMDb by title with retry logic and timeout
    """
    if not title or not isinstance(title, str):
        raise ValueError("Title must be a non-empty string")

    try:
        # First try TMDb
        tmdb_url = f"https://api.themoviedb.org/3/search/movie?api_key={config.tmdb_api_key}&query={title}"
        if year:
            tmdb_url += f"&year={year}"

        tmdb_response = metadata_session.get(tmdb_url, timeout=10)
        tmdb_response.raise_for_status()
        tmdb_data = tmdb_response.json()

        if tmdb_data.get('results'):
            movie = tmdb_data['results'][0]
            tmdb_id = movie['id']

            # Get detailed info from TMDb
            details_url = f"https://api.themoviedb.org/3/movie/{tmdb_id}?api_key={config.tmdb_api_key}"
            details_response = metadata_session.get(details_url, timeout=10)
            details_response.raise_for_status()
            movie_details = details_response.json()

            # Get credits
            credits_url = f"https://api.themoviedb.org/3/movie/{tmdb_id}/credits?api_key={config.tmdb_api_key}"
            credits_response = metadata_session.get(credits_url, timeout=10)
            credits_response.raise_for_status()
            credits = credits_response.json()

            # Get images
            images_url = f"https://api.themoviedb.org/3/movie/{tmdb_id}/images?api_key={config.tmdb_api_key}"
            images_response = metadata_session.get(images_url, timeout=10)
            images_response.raise_for_status()
            images = images_response.json()

            # Get OMDb data
            omdb_data = {}
            if movie_details.get('imdb_id'):
                omdb_url = f"http://www.omdbapi.com/?apikey={config.omdb_api_key}&i={movie_details.get('imdb_id', '')}"
                omdb_response = metadata_session.get(omdb_url, timeout=10)
                omdb_response.raise_for_status()
                omdb_data = omdb_response.json()

            # Get reviews from TMDb
            reviews = []
            try:
                reviews_url = f"https://api.themoviedb.org/3/movie/{tmdb_id}/reviews?api_key={config.tmdb_api_key}"
                reviews_response = metadata_session.get(reviews_url, timeout=10)
                reviews_response.raise_for_status()
                reviews_data = reviews_response.json()

                # Get top 5 reviews
                for review in reviews_data.get('results', [])[:5]:
                    reviews.append({
                        'source': 'TMDb User Review',
                        'author': review.get('author', 'Anonymous'),
                        'content': review.get('content', ''),
                        'rating': review.get('author_details', {}).get('rating', 0)
                    })

                logger.info(f"Fetched {len(reviews)} reviews for {movie_details.get('title')}")
            except Exception as e:
                logger.warning(f"Failed to fetch reviews: {e}")

            # Combine synopsis from both TMDb and OMDb for richer content
            tmdb_overview = movie_details.get('overview', '')
            omdb_plot = omdb_data.get('Plot', '') if omdb_data else ''

            # Use the longer/more detailed plot
            if omdb_plot and len(omdb_plot) > len(tmdb_overview):
                synopsis = omdb_plot
            else:
                synopsis = tmdb_overview

            # Combine metadata
            metadata = {
                'title': movie_details.get('title'),
                'original_title': movie_details.get('original_title'),
                'year': movie_details.get('release_date', '')[:4] if movie_details.get('release_date') else '',
                'runtime': movie_details.get('runtime'),
                'genres': [genre['name'] for genre in movie_details.get('genres', [])],
                'director': next((crew['name'] for crew in credits.get('crew', []) if crew.get('job') == 'Director'), ''),
                'cast': [cast['name'] for cast in credits.get('cast', [])[:5]],
                'plot': synopsis,  # Enhanced synopsis
                'synopsis': synopsis,  # Same as plot for compatibility
                'rating': movie_details.get('vote_average'),
                'vote_count': movie_details.get('vote_count', 0),
                'poster_path': images.get('posters', [{}])[0].get('file_path', '') if images.get('posters') else '',
                'backdrop_path': images.get('backdrops', [{}])[0].get('file_path', '') if images.get('backdrops') else '',
                'imdb_id': movie_details.get('imdb_id'),
                'tmdb_id': tmdb_id,
                'reviews': reviews,  # Add reviews
                'omdb_data': omdb_data,
                'tagline': movie_details.get('tagline', ''),  # Add tagline
                'mpaa_rating': omdb_data.get('Rated', '') if omdb_data else '',  # MPAA rating
                'awards': omdb_data.get('Awards', '') if omdb_data else ''  # Awards info
            }

            return metadata
    except requests.exceptions.RequestException as e:
        logger.error(f"API request failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="External API service unavailable"
        )
    except Exception as e:
        logger.error(f"Failed to fetch metadata: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch metadata"
        )

    return None


def save_metadata_to_db(dvd_id: str, metadata: dict):
    """
    Save metadata to SQLite database with proper transaction handling
    """
    if not dvd_id or not metadata:
        raise ValueError("DVD ID and metadata are required")

    try:
        conn = db_manager.get_connection()
        cursor = conn.cursor()

        cursor.execute('''
            INSERT OR REPLACE INTO dvd_metadata
            (dvd_id, title, year, imdb_id, tmdb_id, metadata)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (
            dvd_id,
            metadata.get('title'),
            metadata.get('year'),
            metadata.get('imdb_id'),
            metadata.get('tmdb_id'),
            json.dumps(metadata)
        ))

        conn.commit()
    except sqlite3.Error as e:
        logger.error(f"Database error: {e}")
        conn.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database operation failed"
        )


def get_metadata_from_db(dvd_id: str) -> Optional[Dict[str, Any]]:
    """
    Get metadata from SQLite database with proper error handling
    """
    if not dvd_id:
        raise ValueError("DVD ID is required")

    try:
        conn = db_manager.get_connection()
        cursor = conn.cursor()

        cursor.execute('''
            SELECT metadata FROM dvd_metadata WHERE dvd_id = ?
        ''', (dvd_id,))

        row = cursor.fetchone()

        if row:
            return json.loads(row[0])
        return None
    except sqlite3.Error as e:
        logger.error(f"Database error: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database operation failed"
        )


# Art caching with proper error handling and validation
def cache_art_local(metadata: dict) -> Optional[str]:
    """
    Cache art images locally with proper error handling
    """
    if not metadata or not metadata.get('imdb_id'):
        return None

    try:
        imdb_id = metadata.get('imdb_id')

        # Check if art already cached
        conn = db_manager.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT file_path FROM art_cache WHERE imdb_id = ?
        ''', (imdb_id,))
        row = cursor.fetchone()

        if row:
            return row[0]

        # Download poster art
        poster_path = metadata.get('poster_path')
        if poster_path:
            poster_url = f"https://image.tmdb.org/t/p/w500{poster_path}"

            response = metadata_session.get(poster_url, timeout=10)
            response.raise_for_status()

            if response.status_code == 200:
                art_filename = f"mcm_id__{imdb_id}.jpg"
                art_path = config.art_cache_dir / art_filename

                # Create cache directory if it doesn't exist
                config.art_cache_dir.mkdir(parents=True, exist_ok=True)

                with open(art_path, 'wb') as f:
                    f.write(response.content)

                # Save to database
                cursor.execute('''
                    INSERT INTO art_cache (art_id, imdb_id, file_path)
                    VALUES (?, ?, ?)
                ''', (art_filename, imdb_id, str(art_path)))

                conn.commit()

                return str(art_path)

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to download art: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to download art from external service"
        )
    except sqlite3.Error as e:
        logger.error(f"Database error while caching art: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database operation failed"
        )
    except Exception as e:
        logger.error(f"Failed to cache art: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to cache art"
        )

    return None


# API Routes with proper error handling
@app.get("/", response_model=Dict[str, Any])
async def root():
    """
    Root endpoint with server information and cache stats
    """
    try:
        return {
            "message": "DVD Metadata Server is running",
            "version": app.version,
            "cache_stats": get_cache_stats()
        }
    except Exception as e:
        logger.error(f"Failed to get cache stats: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve cache statistics"
        )


@app.get("/redir/allservices/", response_model=Dict[str, Any])
async def all_services():
    """
    Handle WMP service discovery request with proper response format
    """
    try:
        return {
            "services": [
                {
                    "name": "DVD Wizard",
                    "url": "/redir/getmdrdvd/",
                    "version": "1.0"
                }
            ]
        }
    except Exception as e:
        logger.error(f"Failed to get services: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve services information"
        )


@app.get("/redir/getmdrdvd/", response_class=StreamingResponse)
async def get_mdr_dvd(request: Request):
    """
    Windows Media Center getmdrdvd endpoint - the actual endpoint WMC calls
    """
    try:
        # Log the full request for debugging
        dvdid_raw = request.query_params.get("DVDID", "")
        locale = request.query_params.get("locale", "")
        version = request.query_params.get("version", "")

        logger.info(f"Received getmdrdvd request - DVDID: {dvdid_raw}, Locale: {locale}, Version: {version}")

        if not dvdid_raw:
            error_xml = '<?xml version="1.0" encoding="utf-8"?><METADATA><ERROR>DVDID parameter is required</ERROR></METADATA>'
            return StreamingResponse(
                iter([error_xml.encode('utf-8')]),
                media_type="text/xml"
            )

        # Normalize DVDID (handle pipe-separated format from WMC)
        dvdid_raw_decoded = urllib.parse.unquote(dvdid_raw)
        dvdid = normalize_dvdid(dvdid_raw_decoded)
        logger.info(f"Normalized DVDID: {dvdid}")

        # Get metadata from database
        metadata = get_metadata_from_db(dvdid)

        if not metadata:
            logger.warning(f"No metadata found for DVDID: {dvdid}")
            error_xml = f'<?xml version="1.0" encoding="utf-8"?><METADATA><ERROR>No metadata found for DVDID: {dvdid}</ERROR><MESSAGE>Please register this DVD using the interactive terminal</MESSAGE></METADATA>'
            return StreamingResponse(
                iter([error_xml.encode('utf-8')]),
                media_type="text/xml"
            )

        # Generate WMC XML
        xml_content = generate_wmc_xml(metadata, dvdid)
        logger.info(f"Generated XML for DVDID: {dvdid}, Title: {metadata.get('title')}")

        # Persist XML + art into YAMMM/WMC cache folders
        persist_wmc_cache(dvdid_raw_decoded, metadata, xml_content)

        return StreamingResponse(
            iter([xml_content.encode('utf-8')]),
            media_type="text/xml"
        )
    except ValueError as e:
        error_xml = f'<?xml version="1.0" encoding="utf-8"?><METADATA><ERROR>{str(e)}</ERROR></METADATA>'
        return StreamingResponse(
            iter([error_xml.encode('utf-8')]),
            media_type="text/xml"
        )
    except Exception as e:
        logger.error(f"Failed to process getmdrdvd request: {e}")
        error_xml = f'<?xml version="1.0" encoding="utf-8"?><METADATA><ERROR>Internal server error: {str(e)}</ERROR></METADATA>'
        return StreamingResponse(
            iter([error_xml.encode('utf-8')]),
            media_type="text/xml"
        )


@app.get("/redir/dvdwizard/", response_class=StreamingResponse)
async def dvd_wizard(request: Request):
    """
    DVD Wizard endpoint (legacy) - redirects to getmdrdvd
    """
    return await get_mdr_dvd(request)


@app.get("/dvdinfopages/querycrcextendedMCE.aspx", response_class=StreamingResponse)
async def query_crc_extended_mce(request: Request):
    """
    Windows Media Center extended metadata endpoint (MCE format)
    This is what WMC actually calls!
    """
    try:
        # Log the full request
        dvdid_raw = request.query_params.get("DVDID", "")
        locale = request.query_params.get("locale", "")
        client_version = request.query_params.get("clientVersion", "")

        logger.info(f"Received querycrcextendedMCE request - DVDID: {dvdid_raw}, Locale: {locale}, Version: {client_version}")

        if not dvdid_raw:
            error_xml = '<?xml version="1.0"?><METADATA><e>DVDID parameter is required</e></METADATA>'
            return StreamingResponse(
                iter([error_xml.encode('utf-8')]),
                media_type="text/xml"
            )

        # Normalize DVDID (handle URL encoding and pipe-separated format)
        dvdid_decoded = urllib.parse.unquote(dvdid_raw)
        dvdid = normalize_dvdid(dvdid_decoded)
        logger.info(f"Normalized DVDID: {dvdid} (from {dvdid_raw})")

        # --- Check in-memory XML cache first ---
        cached_xml = get_cached_xml(dvdid)
        if cached_xml:
            logger.info(f"Serving CACHED XML for DVDID: {dvdid} (skipping DB + generation)")
            return StreamingResponse(
                iter([cached_xml.encode('utf-8')]),
                media_type="text/xml"
            )

        # Get metadata from database
        metadata = get_metadata_from_db(dvdid)

        if not metadata:
            logger.warning(f"No metadata found for DVDID: {dvdid}")
            error_xml = f'<?xml version="1.0"?><METADATA><e>No metadata found for DVDID: {dvdid}</e></METADATA>'
            return StreamingResponse(
                iter([error_xml.encode('utf-8')]),
                media_type="text/xml"
            )

        # Log actual stored imdb_id so mismatches are visible
        logger.info(f"DB metadata for {dvdid} — title: {metadata.get('title')}, imdb_id: {metadata.get('imdb_id')}, year: {metadata.get('year')}")

        # Generate WMC XML
        xml_content = generate_wmc_xml(metadata, dvdid)
        logger.info(f"Generated XML for DVDID: {dvdid}, Title: {metadata.get('title')}")

        # Persist XML + art into YAMMM/WMC cache folders
        persist_wmc_cache(dvdid_decoded, metadata, xml_content)

        # Store in memory cache for subsequent WMC polls
        set_cached_xml(dvdid, xml_content)

        return StreamingResponse(
            iter([xml_content.encode('utf-8')]),
            media_type="text/xml"
        )
    except Exception as e:
        logger.error(f"Failed to process querycrcextendedMCE request: {e}")
        error_xml = f'<?xml version="1.0"?><METADATA><e>Internal server error: {str(e)}</e></METADATA>'
        return StreamingResponse(
            iter([error_xml.encode('utf-8')]),
            media_type="text/xml"
        )


@app.get("/dvdinfopages/querycrcbasicMCE.aspx", response_class=StreamingResponse)
async def query_crc_basic_mce(request: Request):
    """
    Windows Media Center basic metadata endpoint (MCE format)
    Falls back to extended if available
    """
    logger.info("Received querycrcbasicMCE request - redirecting to extended")
    return await query_crc_extended_mce(request)


@app.get("/art/{art_id}", response_class=StreamingResponse)
async def serve_art(art_id: str):
    """
    Serve cached art images with proper error handling
    """
    try:
        if not art_id or not isinstance(art_id, str):
            raise ValueError("Invalid art ID")

        art_path = config.art_cache_dir / art_id

        if art_path.exists():
            return StreamingResponse(
                open(art_path, "rb"),
                media_type="image/jpeg"
            )
        else:
            raise HTTPException(status_code=404, detail="Art not found")
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"Failed to serve art: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to serve art"
        )


@app.get("/art/dvd/{dvdid}/{size}")
async def serve_dvd_art_proxy(dvdid: str, size: str):
    """
    Art proxy endpoint for WMC.
    Serves cover art via HTTP with mandatory headers.
    size: L (large), M (medium), S (small)
    """
    try:
        dvdid = normalize_dvdid(dvdid)

        metadata = get_metadata_from_db(dvdid)
        if not metadata or not metadata.get('imdb_id'):
            raise HTTPException(status_code=404, detail="DVDID not found or no IMDB ID")

        imdb_id = metadata['imdb_id']

        # Map size letter to filename prefix
        prefix = ""
        if size.upper() == 'L':
            prefix = "large_"
        elif size.upper() == 'S':
            prefix = "small_"

        art_path = config.art_cache_dir / f"{prefix}mcm_id__{imdb_id}.jpg"

        # Fallback to base (medium) if requested variant missing
        if not art_path.exists():
            art_path = config.art_cache_dir / f"mcm_id__{imdb_id}.jpg"

        if not art_path.exists():
            logger.warning(f"Art not found for {dvdid} (size={size}): {art_path}")
            raise HTTPException(status_code=404, detail="Art file not found")

        return FileResponse(
            path=art_path,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-cache",
                "Content-Length": str(art_path.stat().st_size)
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error serving proxy art: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/dvdcover/{art_id}", response_class=StreamingResponse)
async def serve_dvd_cover(art_id: str):
    """
    Serve DVD cover art - WMC expects images at /dvdcover/ path
    Handles size variants: large_mcm_id__xxx.jpg, mcm_id__xxx.jpg, small_mcm_id__xxx.jpg
    """
    try:
        if not art_id or not isinstance(art_id, str):
            raise ValueError("Invalid art ID")

        # Remove query parameters if present (WMC sends locale, etc.)
        art_filename = art_id.split('?')[0]

        logger.info(f"Serving DVD cover: {art_filename}")

        # Try the requested file first
        art_path = config.art_cache_dir / art_filename

        if art_path.exists():
            logger.info(f"Cover art found: {art_path}")
            return StreamingResponse(
                open(art_path, "rb"),
                media_type="image/jpeg"
            )

        # If not found, try size variants
        # Extract IMDB ID from filename
        if "mcm_id__" in art_filename:
            # Get the base filename without size prefix
            base_name = art_filename.replace("large_", "").replace("small_", "")

            # Try different sizes
            size_variants = [
                art_filename,  # Original requested
                f"large_{base_name}",
                base_name,  # Medium (no prefix)
                f"small_{base_name}"
            ]

            for variant in size_variants:
                variant_path = config.art_cache_dir / variant
                if variant_path.exists():
                    logger.info(f"Cover art found (variant): {variant_path}")
                    return StreamingResponse(
                        open(variant_path, "rb"),
                        media_type="image/jpeg"
                    )

        # If still not found, return 404
        logger.warning(f"Cover art not found: {art_filename} (tried all variants)")
        raise HTTPException(status_code=404, detail=f"Art not found: {art_filename}")
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to serve DVD cover: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to serve art"
        )


@app.get("/cache/stats", response_model=Dict[str, Any])
async def cache_stats():
    """
    Get cache statistics with proper error handling
    """
    try:
        return get_cache_stats()
    except Exception as e:
        logger.error(f"Failed to get cache stats: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve cache statistics"
        )


@app.post("/cache/sync/{dvdid}", response_model=Dict[str, Any])
async def cache_sync(dvdid: str, refresh: bool = False):
    """
    Sync cache for a DVDID:
    - Optionally refresh metadata from TMDb/OMDb (refresh=true)
    - Save metadata to DB
    - Generate XML and persist to YAMMM cache
    - Cache/mirror cover art to YAMMM cache
    """
    try:
        dvdid = normalize_dvdid(dvdid)

        # Get existing metadata
        metadata = get_metadata_from_db(dvdid)
        if not metadata:
            raise HTTPException(status_code=404, detail=f"No metadata found for DVDID: {dvdid}")

        # Optionally refresh metadata (adds reviews, updated fields)
        if refresh:
            title = metadata.get("title")
            year_str = metadata.get("year")
            year = int(year_str) if year_str else None
            if title:
                refreshed = fetch_metadata_by_title(title, year)
                if refreshed:
                    metadata = refreshed
                    save_metadata_to_db(dvdid, metadata)
            else:
                logger.warning(f"Refresh requested but title missing for DVDID: {dvdid}")

        # Generate and persist XML + art
        xml_content = generate_wmc_xml(metadata, dvdid)
        persist_wmc_cache(dvdid, metadata, xml_content)

        # Invalidate memory cache so WMC sees new XML
        invalidate_cached_xml(dvdid)
        invalidate_favicon_cache()

        return {
            "success": True,
            "dvdid": dvdid,
            "refreshed": bool(refresh),
            "message": "Cache sync completed"
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Cache sync failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Cache sync failed"
        )


@app.get("/test", response_model=Dict[str, Any])
async def test():
    """
    Test endpoint with proper response format
    """
    try:
        return {"message": "Test endpoint is working", "status": "OK"}
    except Exception as e:
        logger.error(f"Test endpoint failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Test endpoint failed"
        )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """
    Serve the most recently registered DVD's cover art as favicon.
    Uses _favicon_path cache to avoid hitting DB on every browser poll.
    Falls back to a transparent PNG only if no cover art exists at all.
    """
    global _favicon_path
    import base64

    # --- resolve path on first call or after invalidation ---
    if _favicon_path is None or not _favicon_path.exists():
        try:
            conn = db_manager.get_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT imdb_id FROM dvd_metadata WHERE imdb_id != '' ORDER BY rowid DESC LIMIT 1")
            row = cursor.fetchone()
            if row:
                imdb_id = row[0]
                for fname in (f"mcm_id__{imdb_id}.jpg",
                              f"large_mcm_id__{imdb_id}.jpg",
                              f"small_mcm_id__{imdb_id}.jpg"):
                    candidate = config.art_cache_dir / fname
                    if candidate.exists():
                        _favicon_path = candidate
                        break
        except Exception as e:
            logger.debug(f"favicon: DB lookup failed ({e})")

    # --- serve cached path if we have one ---
    if _favicon_path and _favicon_path.exists():
        return FileResponse(path=_favicon_path, media_type="image/jpeg")

    # --- fallback: 1x1 transparent PNG ---
    TRANSPARENT_PNG = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    return StreamingResponse(iter([TRANSPARENT_PNG]), media_type="image/png")


@app.post("/ui/map", response_model=Dict[str, Any])
async def map_dvd(dvdid: str, title: str, year: int):
    """
    Map DVDID to metadata manually with proper validation
    """
    try:
        if not dvdid or not title or not isinstance(year, int):
            raise ValueError("Invalid input parameters")

        # Normalize DVDID
        dvdid = normalize_dvdid(dvdid)

        # Fetch metadata by title
        metadata = fetch_metadata_by_title(title, year)

        if metadata:
            save_metadata_to_db(dvdid, metadata)
            cache_art(metadata)
            xml_content = generate_wmc_xml(metadata, dvdid)
            persist_wmc_cache(dvdid, metadata, xml_content)
            return {"success": True, "message": "DVDID mapped successfully"}
        else:
            return {"success": False, "message": "Metadata not found"}
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"Failed to map DVD: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to map DVD"
        )


# Terminal Interactive Mode
def run_interactive_terminal():
    """Run interactive terminal for DVD registration"""
    time.sleep(2)  # Wait for server to start

    print("\n" + "=" * 70)
    print("🎬 DVD METADATA SERVER - INTERACTIVE TERMINAL")
    print("=" * 70)
    print("\nType 'help' for commands or 'exit' to quit")

    while True:
        try:
            print("\n" + "-" * 70)
            command = input("DVD> ").strip()

            if not command:  # Handle empty input
                continue

            command_lower = command.lower()

            if command_lower == "exit" or command_lower == "quit":
                print("👋 Exiting interactive mode...")
                break

            elif command_lower == "help":
                print("\nAvailable commands:")
                print("  register   - Register a new DVD (offline, manual entry)")
                print("  delete <dvdid> - Delete a DVD and clear its cache")
                print("  fix <dvdid>    - Re-register a DVD (fix wrong IMDB ID etc.)")
                print("  test <dvdid>   - Test DVD metadata endpoint")
                print("  stats      - Show cache statistics")
                print("  list       - List all registered DVDs")
                print("  help       - Show this help")
                print("  exit       - Exit interactive mode")

            elif command_lower == "register":
                print("\nDVD REGISTRATION (ONLINE MODE)")
                print("-" * 70)
                print("Online lookup via TMDb/OMDb (includes reviews)")

                # Choice: path or manual DVDID
                choice = input("Use (1) DVD path or (2) manual DVDID? [1/2]: ").strip()

                dvdid = None
                if choice == "1":
                    disc_path = input("Enter DVD VIDEO_TS folder path: ").strip()
                    if disc_path:
                        try:
                            dvdid = generate_dvdid_hash(disc_path)
                            print(f"OK: Generated DVDID: {dvdid}")
                        except Exception as e:
                            print(f"Error: {e}")
                            continue
                elif choice == "2":
                    dvdid_input = input("Enter DVDID (format: 9313fa81|de52ac40 or just 9313fa81): ").strip()
                    dvdid = normalize_dvdid(dvdid_input)
                    print(f"OK: Using DVDID: {dvdid}")
                else:
                    print("Invalid choice!")
                    continue

                if not dvdid:
                    print("DVDID is required!")
                    continue

                # --- Collect minimal info and fetch metadata online ---
                print("ENTER MOVIE DETAILS (ONLINE LOOKUP)")
                print("-" * 70)

                title = input("Title: ").strip()
                if not title:
                    print("Title is required!")
                    continue

                year_input = input("Year (optional): ").strip()
                year = None
                if year_input:
                    try:
                        year = int(year_input)
                    except ValueError:
                        print("Invalid year, continuing without it.")
                        year = None

                # Fetch metadata online
                try:
                    metadata = fetch_metadata_by_title(title, year)
                except Exception as e:
                    print(f"Failed to fetch metadata online: {e}")
                    continue

                if not metadata:
                    print("No metadata found online. Try a different title/year.")
                    continue

                # Show preview
                print("Found:")
                print(f"   Title: {metadata.get('title')} ({metadata.get('year')})")
                print(f"   IMDB:  {metadata.get('imdb_id')}")
                print(f"   Dir:   {metadata.get('director')}")
                print(f"   Cast:  {', '.join(metadata.get('cast', [])[:3])}")
                print(f"   Genre: {', '.join(metadata.get('genres', []))}")

                # --- Save metadata ---
                print("Saving metadata...")
                try:
                    save_metadata_to_db(dvdid, metadata)
                    print("OK: Metadata saved to database")
                except Exception as e:
                    print(f"Failed to save metadata: {e}")
                    continue

                # --- Handle cover art (online) ---
                try:
                    cache_art(metadata)
                except Exception as e:
                    print(f"Cover art download failed: {e}")

                # Persist XML + art in YAMMM/WMC cache
                try:
                    xml_content = generate_wmc_xml(metadata, dvdid)
                    persist_wmc_cache(dvdid, metadata, xml_content)
                except Exception as e:
                    print(f"Failed to persist WMC cache: {e}")

                # Invalidate caches so WMC + favicon pick up fresh data
                invalidate_favicon_cache()
                invalidate_cached_xml(dvdid)

                # --- Print summary ---
                print(f"{'=' * 70}")
                print("DVD REGISTERED SUCCESSFULLY!")
                print(f"{'=' * 70}")
                print(f"   DVDID:     {dvdid}")
                print(f"   Title:     {metadata.get('title')} ({metadata.get('year')})")
                print(f"   Director:  {metadata.get('director')}")
                print(f"   Cast:      {', '.join(metadata.get('cast', [])[:3])}")
                print(f"   Genre:     {', '.join(metadata.get('genres', []))}")
                print(f"   Runtime:   {metadata.get('runtime')} min")
                print(f"   Rating:    {metadata.get('mpaa_rating')}")
                synopsis_preview = str(metadata.get('synopsis', ''))
                print(f"   Synopsis:  {synopsis_preview[:60]}..." if len(synopsis_preview) > 60 else f"   Synopsis:  {synopsis_preview}")
                print(f"   Art:       {'OK' if metadata.get('poster_path') else 'Not set'}")
                print(f"   Test URL:  http://localhost:80/redir/getmdrdvd/?DVDID={dvdid}")
                print(f"{'=' * 70}")

            elif command_lower.startswith("delete "):
                dvdid_raw = command.split(" ", 1)[1].strip()
                if not dvdid_raw:
                    print("❌ Usage: delete <dvdid>")
                    continue
                dvdid = normalize_dvdid(dvdid_raw)

                # Show what we're about to delete
                metadata = get_metadata_from_db(dvdid)
                if not metadata:
                    print(f"❌ No DVD registered with DVDID: {dvdid}")
                    continue

                print(f"\n🗑️  DELETE DVD")
                print(f"-" * 70)
                print(f"   DVDID:  {dvdid}")
                print(f"   Title:  {metadata.get('title')} ({metadata.get('year')})")
                print(f"   IMDB:   {metadata.get('imdb_id')}")
                confirm = input("   Are you sure? (yes/no): ").strip().lower()

                if confirm in ("yes", "y"):
                    try:
                        # Delete from database
                        conn = db_manager.get_connection()
                        cursor = conn.cursor()
                        cursor.execute("DELETE FROM dvd_metadata WHERE dvd_id = ?", (dvdid,))
                        conn.commit()

                        # Remove cover art files
                        imdb_id = metadata.get('imdb_id', '')
                        if imdb_id:
                            for prefix in ["large_", "", "small_"]:
                                art_file = config.art_cache_dir / f"{prefix}mcm_id__{imdb_id}.jpg"
                                if art_file.exists():
                                    art_file.unlink()
                                    print(f"   🗑️  Removed: {art_file.name}")

                        # Clear caches
                        invalidate_cached_xml(dvdid)
                        invalidate_favicon_cache()

                        print(f"✅ DVD {dvdid} deleted successfully")
                    except Exception as e:
                        print(f"❌ Error deleting: {e}")
                else:
                    print("   Cancelled.")

            elif command_lower.startswith("fix "):
                dvdid_raw = command.split(" ", 1)[1].strip()
                if not dvdid_raw:
                    print("❌ Usage: fix <dvdid>")
                    continue
                dvdid = normalize_dvdid(dvdid_raw)

                # Show current state
                metadata = get_metadata_from_db(dvdid)
                if not metadata:
                    print(f"❌ No DVD registered with DVDID: {dvdid}")
                    print(f"   Use 'register' to add it first.")
                    continue

                print(f"\n🔧 FIX DVD: {metadata.get('title')} ({metadata.get('year')})")
                print(f"-" * 70)
                print(f"   Current IMDB ID:  {metadata.get('imdb_id')}")
                print(f"   Current Director: {metadata.get('director')}")
                print(f"   Current Synopsis: {str(metadata.get('synopsis', ''))[:60]}...")
                print(f"\n   Press Enter on any field to keep current value.")
                print("-" * 70)

                # Collect updates — blank = keep current
                new_imdb = input(f"   IMDB ID [{metadata.get('imdb_id', '')}]: ").strip()
                new_title = input(f"   Title [{metadata.get('title', '')}]: ").strip()
                new_year = input(f"   Year [{metadata.get('year', '')}]: ").strip()
                new_dir = input(f"   Director [{metadata.get('director', '')}]: ").strip()
                new_cast = input(f"   Cast [{', '.join(metadata.get('cast', []))}]: ").strip()
                new_genre = input(f"   Genres [{', '.join(metadata.get('genres', []))}]: ").strip()
                new_run = input(f"   Runtime [{metadata.get('runtime', '')}]: ").strip()
                new_mpaa = input(f"   MPAA [{metadata.get('mpaa_rating', '')}]: ").strip()
                new_syn = input(f"   Synopsis (Enter to keep, or type new): ").strip()
                new_tag = input(f"   Tagline [{metadata.get('tagline', '')}]: ").strip()

                # Apply updates — only overwrite if user typed something
                if new_imdb:
                    metadata['imdb_id'] = new_imdb
                if new_title:
                    metadata['title'] = new_title
                if new_year:
                    try:
                        metadata['year'] = str(int(new_year))
                    except ValueError:
                        print("⚠️  Invalid year, keeping current")
                if new_dir:
                    metadata['director'] = new_dir
                if new_cast:
                    metadata['cast'] = [c.strip() for c in new_cast.split(",")]
                if new_genre:
                    metadata['genres'] = [g.strip() for g in new_genre.split(",")]
                if new_run:
                    try:
                        metadata['runtime'] = int(new_run)
                    except ValueError:
                        print("⚠️  Invalid runtime, keeping current")
                if new_mpaa:
                    metadata['mpaa_rating'] = new_mpaa.upper()
                if new_syn:
                    metadata['synopsis'] = new_syn
                    metadata['plot'] = new_syn
                if new_tag:
                    metadata['tagline'] = new_tag

                # Cover art update?
                imdb_id = metadata.get('imdb_id', '')
                print(f"\n🎨 Cover art (current IMDB: {imdb_id})")
                art_choice = input("   Update cover art? (1=yes, 2=no) [2]: ").strip()
                art_path_input = ""
                if art_choice == "1":
                    art_path_input = input("   Path to new image: ").strip()
                    if not Path(art_path_input).exists():
                        print(f"   ⚠️  Not found: {art_path_input} - skipping")
                        art_path_input = ""

                # Save updated metadata
                try:
                    save_metadata_to_db(dvdid, metadata)
                    print(f"\n✅ Metadata updated in database")
                except Exception as e:
                    print(f"❌ Save failed: {e}")
                    continue

                # Copy new art if provided
                if art_path_input and imdb_id:
                    try:
                        src = Path(art_path_input)
                        WMC_ART_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                        for prefix in ["large_", "", "small_"]:
                            art_fname = f"{prefix}mcm_id__{imdb_id}.jpg"
                            dest = config.art_cache_dir / art_fname
                            shutil.copy2(src, dest)
                            # Mirror to WMC art cache
                            shutil.copy2(dest, WMC_ART_CACHE_DIR / art_fname)
                            print(f"   ✅ {art_fname}")
                        print("✅ Cover art updated!")
                    except Exception as e:
                        print(f"❌ Art copy failed: {e}")

                # Invalidate caches so WMC + favicon pick up changes
                invalidate_cached_xml(dvdid)
                invalidate_favicon_cache()
                print(f"✅ XML cache cleared — WMC will fetch fresh data next time")

                print(f"\n{'=' * 70}")
                print(f"🔧 FIX COMPLETE")
                print(f"{'=' * 70}")
                print(f"   DVDID:     {dvdid}")
                print(f"   Title:     {metadata.get('title')} ({metadata.get('year')})")
                print(f"   IMDB:      {metadata.get('imdb_id')}")
                print(f"   Director:  {metadata.get('director')}")
                print(f"   Synopsis:  {str(metadata.get('synopsis', ''))[:60]}...")
                print(f"{'=' * 70}")

            elif command_lower.startswith("test "):
                dvdid_raw = command.split(" ", 1)[1].strip()
                if dvdid_raw:
                    dvdid = normalize_dvdid(dvdid_raw)
                    print(f"\n🧪 Testing DVDID: {dvdid} (raw: {dvdid_raw})")
                    try:
                        metadata = get_metadata_from_db(dvdid)
                        if metadata:
                            print(f"✅ Metadata found:")
                            print(f"   Title: {metadata.get('title')}")
                            print(f"   Year: {metadata.get('year')}")
                            print(f"   Endpoint: http://localhost:80/redir/getmdrdvd/?DVDID={dvdid}")
                        else:
                            print(f"❌ No metadata found for DVDID: {dvdid}")
                    except Exception as e:
                        print(f"❌ Error: {e}")
                else:
                    print("❌ Usage: test <dvdid>")

            elif command_lower == "stats":
                try:
                    stats = get_cache_stats()
                    print("\n📊 Cache Statistics:")
                    print(json.dumps(stats, indent=2))
                except Exception as e:
                    print(f"❌ Error: {e}")

            elif command_lower == "list":
                try:
                    conn = db_manager.get_connection()
                    cursor = conn.cursor()
                    cursor.execute("SELECT dvd_id, title, year FROM dvd_metadata ORDER BY title")
                    rows = cursor.fetchall()

                    if rows:
                        print(f"\n📚 Registered DVDs ({len(rows)}):")
                        print("-" * 70)
                        for row in rows:
                            print(f"  {row[1]} ({row[2]}) - DVDID: {row[0]}")
                    else:
                        print("\n📚 No DVDs registered yet")
                except Exception as e:
                    print(f"❌ Error: {e}")

            else:
                print(f"❌ Unknown command: {command}")
                print("   Type 'help' for available commands")

        except KeyboardInterrupt:
            print("\n👋 Exiting interactive mode...")
            break
        except EOFError:
            print("\n👋 Exiting interactive mode...")
            break
        except Exception as e:
            print(f"❌ Error: {e}")


# Start server with proper configuration
if __name__ == "__main__":
    try:
        print("DVD Metadata Server starting...")
        print(f"Cache directory: {config.cache_dir}")
        print(f"Art cache directory: {config.art_cache_dir}")
        print(f"DVD cache directory: {config.dvd_cache_dir}")
        print(f"Database: {config.database_path}")
        print("Server running on http://0.0.0.0:80")
        print("Endpoints:")
        print("  / - Server info and cache stats")
        print("  /redir/allservices/ - Service discovery")
        print("  /redir/getmdrdvd/?DVDID= - WMC DVD Metadata endpoint")
        print("  /dvdinfopages/querycrcextendedMCE.aspx - WMC Extended Metadata (PRIMARY)")
        print("  /dvdinfopages/querycrcbasicMCE.aspx - WMC Basic Metadata")
        print("  /redir/dvdwizard/?DVDID= - Legacy DVD Wizard endpoint")
        print("  /dvdcover/{art_id} - Serve DVD cover art (WMC)")
        print("  /art/{art_id} - Serve cached art")
        print("  /cache/stats - Cache statistics")
        print("  /ui/map - Map DVDID to metadata (POST)")
        print("  /test - Test endpoint")

        # Check if interactive mode is enabled
        interactive_mode = os.getenv("INTERACTIVE_MODE", "true").lower() == "true"

        if interactive_mode:
            print("\n💡 Interactive terminal mode enabled!")
            print("   You can register DVDs directly from the terminal")
            # Start interactive terminal in a separate thread
            terminal_thread = threading.Thread(target=run_interactive_terminal, daemon=True)
            terminal_thread.start()

        uvicorn.run(app, host="0.0.0.0", port=80)
    except ConfigError as e:
        print(f"Configuration error: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"Failed to start server: {e}")
        sys.exit(1)
