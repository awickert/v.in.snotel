#!/usr/bin/env python3
############################################################################
#
# MODULE:       v.in.snotel
#
# AUTHOR(S):    Andrew Wickert
#
# PURPOSE:      Import NRCS SNOTEL station locations and snow time series into GRASS GIS
#
# COPYRIGHT:    (c) 2026 Andrew Wickert
#
#               This program is free software under the GNU General Public
#               License (>=v2). Read the file COPYING that comes with GRASS
#               for details.
#
#############################################################################

#%module
#% description: Import NRCS SNOTEL station locations and snow time series
#% keyword: vector
#% keyword: import
#% keyword: snow
#% keyword: SWE
#% keyword: hydrology
#% keyword: SNOTEL
#%end

#%option G_OPT_V_OUTPUT
#%  key: output
#%  label: Output vector map of station locations
#%  required: yes
#%end

#%option
#%  key: stations
#%  type: string
#%  label: Comma-separated SNOTEL station IDs (numeric; omit to search within region)
#%  required: no
#%end

#%option
#%  key: elements
#%  type: string
#%  label: Comma-separated elements to import
#%  description: WTEQ=SWE(mm), SNWD=snow depth(mm), PREC=precip(mm), TMAX=max temp(C), TMIN=min temp(C)
#%  answer: WTEQ
#%  required: no
#%end

#%option
#%  key: start_date
#%  type: string
#%  label: Start date (YYYY-MM-DD; omit for station record start)
#%  required: no
#%end

#%option
#%  key: end_date
#%  type: string
#%  label: End date (YYYY-MM-DD; omit for today)
#%  required: no
#%end

#%option
#%  key: min_years
#%  type: integer
#%  label: Minimum years of record within requested period
#%  required: no
#%end

#%flag
#%  key: l
#%  description: Import station locations only; skip time series
#%end

import os
import sys
import csv
import io
import sqlite3
import tempfile
import atexit
import datetime as dt_mod

import requests

import grass.script as gs

# ---------------------------------------------------------------------------
# NRCS AWDB report generator base URL
# ---------------------------------------------------------------------------
_AWDB_BASE = 'https://wcc.sc.egov.usda.gov/reportGenerator/view_csv'

# Station inventory: all active + discontinued SNOTEL stations
_INVENTORY_URL = (
    '{base}/customMultipleStationReport/daily/start_of_period/'
    'network=%22SNTL%22/0,0/'
    'stationId,name,state.code,latitude,longitude,elevation,beginDate,endDate'
).format(base=_AWDB_BASE)

# Per-station time series template
# Placeholder fields: {stn_id}, {state}, {start}, {end}, {elements_csv}
_TS_URL = (
    '{base}/customSingleStationReport/daily/{{stn_id}}:{{state}}:SNTL/'
    '{{start}},{{end}}/{{elements_csv}}'
).format(base=_AWDB_BASE)

# Supported element codes and their AWDB API field names
_ELEMENT_FIELDS = {
    'WTEQ': 'Snow Water Equivalent (in) Start of Day Values',
    'SNWD': 'Snow Depth (in) Start of Day Values',
    'PREC': 'Precipitation Accumulation (in) Start of Day Values',
    'TMAX': 'Air Temperature Maximum (degF)',
    'TMIN': 'Air Temperature Minimum (degF)',
}

# Unit conversion functions: raw imperial → metric
_CONVERT = {
    'WTEQ': lambda x: x * 25.4,       # inches → mm
    'SNWD': lambda x: x * 25.4,       # inches → mm
    'PREC': lambda x: x * 25.4,       # inches → mm
    'TMAX': lambda x: (x - 32) * 5/9, # °F → °C
    'TMIN': lambda x: (x - 32) * 5/9,
}

_TMPFILES = []


def cleanup():
    for f in _TMPFILES:
        try:
            os.unlink(f)
        except OSError:
            pass


def _tmpfile(suffix=''):
    p = tempfile.mktemp(suffix=suffix)
    _TMPFILES.append(p)
    return p


def require_package(pkg):
    try:
        __import__(pkg)
    except ImportError:
        gs.fatal(
            "Python package '{}' is required. "
            "Install with: pip3 install --break-system-packages {}".format(pkg, pkg)
        )


def get_mapset_db():
    env = gs.gisenv()
    return os.path.join(
        env['GISDBASE'], env['LOCATION_NAME'], env['MAPSET'],
        'sqlite', 'sqlite.db'
    )


def get_geographic_bbox():
    """Return (lon_min, lat_min, lon_max, lat_max) in WGS84."""
    region = gs.region()
    proj = gs.parse_command('g.proj', flags='g')
    proj_name = proj.get('proj', '')

    if proj_name in ('ll', 'longlat'):
        return region['w'], region['s'], region['e'], region['n']

    # Projected CRS: transform corners with m.proj
    corners = [
        (region['w'], region['s']),
        (region['w'], region['n']),
        (region['e'], region['s']),
        (region['e'], region['n']),
    ]
    lons, lats = [], []
    for x, y in corners:
        proc = gs.Popen(
            ['m.proj', '-i', 'coordinates={},{}'.format(x, y), 'separator=space'],
            stdout=gs.PIPE, stderr=gs.PIPE
        )
        out, _ = proc.communicate()
        parts = out.decode().strip().split()
        if len(parts) >= 2:
            lons.append(float(parts[0]))
            lats.append(float(parts[1]))
    if not lons:
        gs.fatal("Could not determine geographic bounding box.")
    return min(lons), min(lats), max(lons), max(lats)


def fetch_station_inventory():
    """Download the full SNOTEL station inventory from NRCS AWDB.

    Returns list of dicts with keys: station_id, name, state, latitude,
    longitude, elevation, begin_date, end_date.
    """
    gs.message("Fetching SNOTEL station inventory...")
    try:
        resp = requests.get(_INVENTORY_URL, timeout=60)
        resp.raise_for_status()
    except requests.RequestException as e:
        gs.fatal("Cannot fetch SNOTEL inventory: {}".format(e))

    stations = []
    reader = csv.reader(io.StringIO(resp.text))
    header_found = False
    for row in reader:
        # Skip comment/header lines (start with # or are empty)
        if not row or row[0].strip().startswith('#'):
            continue
        if not header_found:
            header_found = True  # first non-comment row is header
            continue
        if len(row) < 8:
            continue
        try:
            stations.append({
                'station_id': row[0].strip(),
                'name':       row[1].strip(),
                'state':      row[2].strip(),
                'latitude':   float(row[3].strip()),
                'longitude':  float(row[4].strip()),
                'elevation':  float(row[5].strip()) if row[5].strip() else None,
                'begin_date': row[6].strip(),
                'end_date':   row[7].strip(),
            })
        except (ValueError, IndexError):
            continue
    gs.message("  {:,} SNOTEL stations in inventory.".format(len(stations)))
    return stations


def filter_stations(stations, bbox, station_ids, min_years, start_date, end_date):
    """Filter station list by bbox/IDs and record length."""
    if station_ids:
        sid_set = set(station_ids)
        stations = [s for s in stations if s['station_id'] in sid_set]
    else:
        lon_min, lat_min, lon_max, lat_max = bbox
        stations = [
            s for s in stations
            if lon_min <= s['longitude'] <= lon_max
            and lat_min <= s['latitude'] <= lat_max
        ]

    if min_years and start_date and end_date:
        sd = dt_mod.date.fromisoformat(start_date)
        ed = dt_mod.date.fromisoformat(end_date)
        def _years_in_period(s):
            try:
                bd = dt_mod.date.fromisoformat(s['begin_date'][:10])
                ex = s['end_date'].strip()
                nd = dt_mod.date.today() if (not ex or ex.startswith('2100')) \
                     else dt_mod.date.fromisoformat(ex[:10])
                overlap_start = max(sd, bd)
                overlap_end   = min(ed, nd)
                if overlap_end <= overlap_start:
                    return 0
                return (overlap_end - overlap_start).days / 365.25
            except (ValueError, TypeError):
                return 0
        stations = [s for s in stations if _years_in_period(s) >= min_years]

    return stations


def geodataframe_to_grass(stations, output):
    """Import station list as a vector point map using geopandas + v.import."""
    require_package('geopandas')
    require_package('shapely')

    import geopandas as gpd
    from shapely.geometry import Point

    if (os.path.exists('/usr/share/proj/proj.db')
            and not os.environ.get('PROJ_DATA')
            and not os.environ.get('PROJ_LIB')):
        os.environ['PROJ_DATA'] = '/usr/share/proj'

    rows = []
    for s in stations:
        rows.append({
            'station_id': s['station_id'],
            'name':       s['name'],
            'state':      s['state'],
            'latitude':   s['latitude'],
            'longitude':  s['longitude'],
            'elevation':  s['elevation'],
            'begin_date': s['begin_date'],
            'end_date':   s['end_date'],
            'geometry':   Point(s['longitude'], s['latitude']),
        })

    gdf = gpd.GeoDataFrame(rows, crs='EPSG:4326')

    # Cast non-geometry columns to object to avoid pandas 3.x Arrow issues
    for col in gdf.columns:
        if col != 'geometry':
            gdf[col] = gdf[col].astype(object)

    tmp_gpkg = _tmpfile('.gpkg')
    # Remove placeholder so fiona can create the GeoPackage itself
    if os.path.exists(tmp_gpkg):
        os.unlink(tmp_gpkg)
    gdf.to_file(tmp_gpkg, driver='GPKG')

    gs.run_command('v.import', input=tmp_gpkg, output=output, overwrite=True)


def get_cat_map(output):
    """Return dict: station_id -> cat from the imported vector."""
    result = gs.parse_command('v.db.select', map=output,
                               columns='cat,station_id', flags='c',
                               separator='pipe')
    cat_map = {}
    for line in result:
        parts = line.split('|')
        if len(parts) == 2:
            try:
                cat_map[parts[1].strip()] = int(parts[0].strip())
            except ValueError:
                continue
    return cat_map


def awdb_element_string(elements):
    """Build the AWDB URL element string from a list of element codes."""
    return ','.join('{}::value'.format(e) for e in elements)


def fetch_and_write_timeseries(stations, cat_map, elements, start_date, end_date,
                                table_name):
    """Download time series for each station and write to mapset SQLite."""
    db_path = get_mapset_db()
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    cur.execute('DROP TABLE IF EXISTS "{}"'.format(table_name))
    cur.execute(
        'CREATE TABLE "{}" '
        '(cat INTEGER, station_id TEXT, datetime TEXT, element TEXT, value REAL)'.format(
            table_name)
    )
    cur.execute(
        'CREATE INDEX "{idx}" ON "{t}" (cat, element, datetime)'.format(
            idx=table_name + '_idx', t=table_name)
    )
    conn.commit()

    elements_str = awdb_element_string(elements)
    total_rows = 0

    for i, stn in enumerate(stations):
        stn_id = stn['station_id']
        state  = stn['state']
        cat    = cat_map.get(stn_id)
        if cat is None:
            continue

        gs.percent(i, len(stations), 2)

        url = _TS_URL.format(
            stn_id=stn_id, state=state,
            start=start_date or stn['begin_date'][:10],
            end=end_date or dt_mod.date.today().isoformat(),
            elements_csv=elements_str
        )

        try:
            resp = requests.get(url, timeout=60)
            resp.raise_for_status()
        except requests.RequestException as e:
            gs.warning("  {} — download failed: {}".format(stn_id, e))
            continue

        rows = []
        reader = csv.reader(io.StringIO(resp.text))
        col_element_map = None  # will be built from header

        for row in reader:
            if not row:
                continue
            line = ','.join(row).strip()
            if line.startswith('#') or line.startswith('Date'):
                # Parse header to build column→element mapping
                if line.startswith('Date'):
                    headers = [h.strip() for h in row]
                    col_element_map = {}
                    for elem, field in _ELEMENT_FIELDS.items():
                        if elem in elements:
                            for ci, h in enumerate(headers):
                                if field in h:
                                    col_element_map[ci] = elem
                                    break
                continue

            if col_element_map is None:
                continue

            date_str = row[0].strip()
            try:
                dt_mod.date.fromisoformat(date_str)
            except ValueError:
                continue

            for ci, elem in col_element_map.items():
                if ci >= len(row):
                    continue
                raw = row[ci].strip()
                if not raw or raw.lower() in ('', 'none', 'nan', 'n/a'):
                    continue
                try:
                    val_imperial = float(raw)
                except ValueError:
                    continue
                val_metric = _CONVERT[elem](val_imperial)
                rows.append((cat, stn_id, date_str, elem, val_metric))

        if rows:
            cur.executemany(
                'INSERT INTO "{}" VALUES (?, ?, ?, ?, ?)'.format(table_name), rows
            )
            conn.commit()
            total_rows += len(rows)

        gs.message("  {} ({}, {}) → {:,} records".format(
            stn_id, stn['name'], state, len(rows)))

    gs.percent(len(stations), len(stations), 2)
    conn.close()
    return total_rows


def main():
    options, flags = gs.parser()
    atexit.register(cleanup)

    output      = options['output']
    stations_str = options['stations']
    elements_str = options['elements']
    start_date  = options['start_date'] or None
    end_date    = options['end_date'] or None
    min_years   = int(options['min_years']) if options['min_years'] else None
    flag_l      = flags['l']

    elements = [e.strip().upper() for e in elements_str.split(',') if e.strip()]
    invalid  = [e for e in elements if e not in _ELEMENT_FIELDS]
    if invalid:
        gs.fatal("Unknown element(s): {}. Choose from: {}.".format(
            ', '.join(invalid), ', '.join(_ELEMENT_FIELDS)))

    require_package('geopandas')
    require_package('shapely')

    station_ids = [s.strip() for s in stations_str.split(',')] if stations_str else None
    bbox = None if station_ids else get_geographic_bbox()

    if not flag_l and not end_date:
        end_date = dt_mod.date.today().isoformat()

    all_stations = fetch_station_inventory()
    stations = filter_stations(all_stations, bbox, station_ids, min_years,
                               start_date, end_date)

    if not stations:
        gs.fatal("No SNOTEL stations found for the specified region/criteria.")

    gs.message("{} station(s) selected.".format(len(stations)))
    geodataframe_to_grass(stations, output)
    gs.message("Station locations imported to '{}'.".format(output))

    if flag_l:
        return

    cat_map    = get_cat_map(output)
    table_name = '{}_timeseries'.format(output)

    gs.message("Fetching time series for {} station(s)...".format(len(stations)))
    total = fetch_and_write_timeseries(
        stations, cat_map, elements, start_date, end_date, table_name
    )

    gs.message("Time series stored: table '{}', {:,} records.".format(
        table_name, total))
    gs.message("Elements: {} (units: mm for WTEQ/SNWD/PREC, °C for TMAX/TMIN)".format(
        ', '.join(elements)))
    gs.message("Query example:")
    gs.message(
        "  db.select sql=\"SELECT datetime, value FROM {t} "
        "WHERE cat=1 AND element='WTEQ' LIMIT 10\"".format(t=table_name)
    )


if __name__ == '__main__':
    main()
