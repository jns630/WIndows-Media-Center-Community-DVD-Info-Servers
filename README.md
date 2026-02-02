# DVD Metadata Server for Windows Media Center

A comprehensive DVD metadata server that provides Windows Media Center (WMC) and Windows Media Player (WMP) with rich DVD information, including metadata, cover art, and automatic DVD detection.

## Features

- **Automatic DVD Detection**: Real-time detection of inserted DVDs and generation of DVDID hashes
- **Metadata Aggregation**: Integration with TMDb and OMDb APIs for comprehensive movie information
- **WMC Integration**: Full Windows Media Center compatibility with DVD Wizard endpoint
- **WMP Integration**: Direct serving for Windows Media Player's Find DVD Information Dialog
- **Multi-Channel Cache**: HTTP serving, WMC ArtCache, WMC DVDInfoCache, and WMP integration
- **Web UI**: User-friendly interface for manual DVDID mapping and metadata editing
- **Cache Management**: Efficient caching of metadata and art with statistics and clearing functionality

## Architecture

```
DVD Disc -> VIDEO_TS -> DVDID Hash -> Metadata Lookup -> Cache Generation -> Multiple Delivery Channels
```

## Installation

### Prerequisites

- Python 3.8 or higher
- Windows 10/11 (for DVD detection)
- DVD drive (for automatic DVD detection)
- YAMMM (Yet Another Media Metadata Manager) installed before running the server

### Setup

1. **Clone the repository:**
   ```bash
   git clone https://github.com/your-repo/dvd-metadata-server.git
   cd dvd-metadata-server
   ```

2. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Install YAMMM (required):**
   - Install YAMMM before running the server.

4. **Configure TMDb API Key:**
   - Sign up for a free TMDb API key at https://www.themoviedb.org/settings/api
   - Edit `app/main.py` and replace `YOUR_TMDB_API_KEY` with your actual TMDb API key

5. **Start the server:**
   ```bash
   python app/main.py
   ```

## Configuration

### API Keys

- **TMDb API Key**: Required for movie metadata (sign up at https://www.themoviedb.org/settings/api)
- **OMDb API Key**: Already configured (c4f06cd7)

### Cache Directories

- **Art Cache**: `cache/art/` - Stores cover art images
- **DVD Cache**: `cache/dvd/` - Stores WMC XML metadata files
- **Database**: `cache/metadata.db` - SQLite database for metadata storage

## Usage

### 1. Automatic DVD Detection

When a DVD is inserted, the server automatically:
1. Detects the DVD and generates a DVDID hash
2. Looks up metadata from TMDb and OMDb APIs
3. Generates WMC-compatible XML metadata
4. Caches art and metadata
5. Makes metadata available to WMC and WMP

### 2. Manual DVD Mapping

Access the web UI at `http://localhost:8000/ui/search` to:
1. Enter DVDID, title, and year
2. Search for matching movies
3. Map DVDID to metadata manually
4. Cache the metadata and art

### 3. WMC Integration

Configure Windows Media Center to use your server:

1. **DNS Redirection**: Redirect `redir.microsoft.com` to your server's IP
2. **DVD Wizard**: WMC will automatically use `http://your-server:8000/redir/dvdwizard/?dvdid=`
3. **Art Cache**: WMC will fetch art from `http://your-server:8000/art/{art_id}`

### 4. WMP Integration

Windows Media Player will automatically:
1. Detect inserted DVDs
2. Use the Find DVD Information Dialog
3. Fetch metadata from `http://your-server:8000/redir/dvdwizard/?dvdid=`

## API Endpoints

### Server Information
- `GET /` - Server info and cache statistics

### WMC Integration
- `GET /redir/dvdwizard/?dvdid={DVDID}` - WMC DVD Wizard endpoint (returns XML metadata)
- `GET /art/{art_id}` - Serve cached art images

### Web UI
- `GET /ui/search` - Find DVD Information UI
- `POST /ui/map` - Map DVDID to metadata manually

### Cache Management
- `GET /cache/stats` - Get cache statistics
- `POST /cache/clear` - Clear all caches

## Cache Management

### Cache Statistics
```bash
curl http://localhost:8000/cache/stats
```

### Clear Cache
```bash
curl -X POST http://localhost:8000/cache/clear
```

## Troubleshooting

### Common Issues

1. **DVD Not Detected**
   - Ensure DVD drive is properly connected
   - Check that `VIDEO_TS` folder exists on the DVD
   - Verify Windows DVD detection is working

2. **Metadata Not Found**
   - Check TMDb API key configuration
   - Verify internet connection
   - Try manual mapping with more specific title/year

3. **Art Not Displaying**
   - Check that art cache directory exists
   - Verify internet connection for art downloads
   - Check TMDb poster paths

4. **WMC Not Connecting**
   - Verify DNS redirection is working
   - Check firewall settings
   - Ensure server is running on correct port

### Debug Mode

Enable debug mode by setting environment variable:
```bash
set DEBUG=True
python app/main.py
```

## Development

### Running Tests

```bash
python -m pytest tests/
```

### Code Style

```bash
black app/
flake8 app/
```

## License

This project is licensed under the MIT License.

## Support

For support and questions, please open an issue on the GitHub repository.

## Acknowledgments

- TMDb API for movie metadata
- OMDb API for additional movie details
- Windows Media Center documentation
- DVDXML.com for DVDID format reference
