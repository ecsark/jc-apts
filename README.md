# Jersey City Apartment & Daycare Tracker

A single-file interactive dashboard for tracking 2-bedroom apartments in Jersey City and Hoboken (Waterfront / Exchange Place, Newport, Paulus Hook, Grove Street / Historic Downtown, Grand St / 99 Ranch, and Hoboken) alongside walking distance to nearby daycares, targeting an early March 2027 move-in.

## Features

- **KPI Summary**: Tracks active buildings, favorites/dismissed counts, active 2BR floor plans, concessions, average net effective rent, average daycare walk time/distance, and move-in target.
- **Filtering & Sorting**: Filter by neighborhood, daycare center, max monthly rent slider, search query (building name, address, notes, daycares, floor plans), map viewport bounds, and dismissed status; sort by price, size, or daycare walk time.
- **Cards, Table & Interactive Map Views**: Switch between expandable building cards (with logged floor plan drawers), a compact comparison table, and a Priceline/Agoda-style interactive map where all matching property names and starting rents appear simultaneously as clickable pills. Zooming or panning the map narrows the visible listing count, sidebar, cards, and table dynamically (with a **Filter as map moves** toggle, manual **Search this area** button, and **Clear area** pill).
  - **Zero-key default**: Uses Leaflet + free OpenStreetMap tiles for simultaneous labeled pins and pan/zoom bounds filtering without an API key.
  - **Optional CARTO Voyager / Google Maps keys**: Click **Map Keys** in the map toolbar to paste a **CARTO Basemaps** API key for cleaner Voyager tiles (`?key=...`), or a restricted **Google Maps JavaScript API** key to switch to Google Maps tiles with custom `OverlayView` labeled pills and the same viewport filtering. (Google's key-free `output=embed` iframe is only used as a last-resort offline fallback because it cannot render multiple custom labels or expose viewport bounds.)
- **Unit Toggle**: Switch smoothly between Metric (`m²` / `m`, default) and Imperial (`sq ft` / `mi`).
- **Listing Management**: Update building status (`Tracking`, `Tour Scheduled`, `Applied`, `Favorite`, `Dismissed`), log new floor plans to existing buildings, or add new buildings from the browser.
- **Check-In Report**: Summarizes favorites/tours, active concessions, average 2BR rent by neighborhood (bar chart), copyable text summary, and a persistent 60-day notice & move-in checklist.
- **Flexible Data Loading**:
  - Fetches `./data.json` automatically when served over HTTP(S) (`Reload Data`).
  - Supports direct disk import via **Import JSON** when opened offline or over `file://`.
  - Exports current state (including checklist) via **Export data.json**.
  - Falls back to `localStorage` and a built-in snapshot if `./data.json` is unavailable.

## Project Structure

| File | Description |
| --- | --- |
| `jersey_city_apartment_daycare_tracking_dashboard.html` | Self-contained dashboard UI (Tailwind CSS via CDN + vanilla JS). |
| `data.json` | Active external data file loaded by the dashboard over HTTP(S). |
| `floorplans/` | Folder for downloaded floor plan images (`.png`, `.jpg`, `.webp`) or PDFs referenced from `floorPlans[].planImageUrl` (populated automatically by `scripts/refresh_data.py` when sites expose direct asset URLs; disable with `--no-download-floorplans`). |
| `starter_external_data_file.json` | Original starter snapshot matching the initial `data.json`. |
| `README.md` | Project documentation and usage guide. |
| `LICENSE` | MIT License. |
| `.gitignore` | Ignores OS, editor, log, and local environment files. |

## Quick Start

### Option 1: Local HTTP server (recommended — live `./data.json`)

From the repository root:

```sh
python3 -m http.server 8000
```

Then open:

```text
http://localhost:8000/jersey_city_apartment_daycare_tracking_dashboard.html
```

The header badge should display **`Source: ./data.json (live)`**.

### Option 2: Open directly via `file://`

Double-click `jersey_city_apartment_daycare_tracking_dashboard.html` in your browser. Because browsers block `fetch('./data.json')` on `file://` URLs, the dashboard starts in snapshot/localStorage mode. Click **Import JSON** in the top bar and select `data.json` (or `starter_external_data_file.json`) to load it directly from disk.

## Data Format (`data.json`)

The dashboard accepts either a JSON array of buildings or an object with `lastUpdated`, `buildings`, and an optional `checklist`:

```json
{
  "lastUpdated": "2026-12-25T16:56:00Z",
  "buildings": [
    {
      "id": "waterside-square-north",
      "name": "Waterside Square North",
      "address": "45 River Dr S, Jersey City, NJ",
      "neighborhood": "Newport",
      "rentMin": 4650,
      "rentMax": 5250,
      "concession": "1 mo free on 13-mo lease",
      "hasConcession": true,
      "sizeMinM2": 96,
      "sizeMaxM2": 112,
      "sizeMinSqft": 1030,
      "sizeMaxSqft": 1205,
      "daycares": [
        { "name": "Bright Horizons", "address": "Newport Center", "walkMin": 3, "distM": 240 }
      ],
      "status": "Favorite",
      "lastChecked": "2026-12-25",
      "notes": "Direct Hudson River promenade access in Newport.",
      "officialUrl": "https://www.newportrentals.com/apartments-jersey-city-for-rent/waterside-square-north/",
      "officialLabel": "Official Floor Plans",
      "floorPlans": [
        {
          "unit": "2BR/2BA River View A",
          "price": 4650,
          "sizeM2": 96,
          "sizeSqft": 1030,
          "moveIn": "2027-03-01",
          "note": "Net effective w/ 1 mo free.",
          "planImageUrl": "./floorplans/waterside-2br-a.png"
        }
      ]
    }
  ]
}
```

### Saving Edits Back to `data.json`

Edits you make in the UI are saved to your browser's `localStorage` immediately. To persist them to disk (or commit updated listings to GitHub):

1. Click **Export data.json**.
2. Replace `data.json` in this directory with the downloaded file.
3. Click **Reload Data** (when served over HTTP) or **Import JSON** (on `file://`).

> **Note:** Prices, concessions, availability dates, and walking distances in `data.json` are tracking snapshots — verify current figures directly on each building's official website. Also note that the UI loads Tailwind CSS and the Inter font from external CDNs, so an internet connection is needed for full styling.

## Hosting on GitHub Pages

If you publish this repository with GitHub Pages, either access:

`https://<username>.github.io/<repo>/jersey_city_apartment_daycare_tracking_dashboard.html`

or rename/copy the HTML file to `index.html` to serve it from the root URL.

## License

This project is licensed under the [MIT License](LICENSE).
