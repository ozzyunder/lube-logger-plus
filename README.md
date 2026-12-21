# LubeLogger Plus: Fuelwise

**Refuelling planner, navigator and running-costs tracker for [LubeLogger](https://github.com/hargata/lubelog).**

Fuelwise runs next to LubeLogger, reads your vehicles and fill-ups from its API, collects live
fuel prices from the Australian state price feeds, and tells you **when, where and how much** to
fill: after your discount dockets and memberships, your regular trips, price cycles and the
detour to get there. It adds a phone navigator that plans fuel stops along a route (with hills,
trailers and speed limits in the fuel model), a log of the drives you actually make, renewal
reminders, invoice scanning and running-cost reports.

* Prices: NSW + TAS (FuelCheck), QLD (Fuel Prices QLD), WA (FuelWatch). Other states: one class
  in `fuelwise/providers/`.
* Works on a phone: install it to the home screen (PWA). GPS features need https.
* Self-hosted, no account, no tracking. Licensed AGPL-3.0.
* An independent companion app: not part of, or endorsed by, the LubeLogger project.

## Quick start (Docker)

```bash
git clone https://github.com/ozzyunder/lube-logger-plus.git && cd lube-logger-plus
cp .env.example .env        # add at least one price feed (see "Getting API access")
docker compose up -d
```

This starts LubeLogger on <http://localhost:8080> and Fuelwise on <http://localhost:5080>.
Already running LubeLogger? Remove the `lubelogger` service from `docker-compose.yml` and set
`FUELWISE_LUBELOGGER_URL` in `.env` to its address.

Then, in Fuelwise:

1. **Settings → Home location** (click the map) and your vehicle's **tank size, reserve and fuels**.
2. Add a fill-up or two in LubeLogger (full-to-full fills give the consumption).
3. Add **discounts** (dockets, memberships) and **trips** (your commute, a road trip).
4. On a phone, open it over **https** (a reverse proxy such as Caddy or Traefik) and *Add to Home
   Screen*; `/nav` is the navigator.

Upgrade: `docker compose pull && docker compose up -d`. Your data is in the `fuelwise-data`
volume (one SQLite file plus uploaded invoices); back it up with the LubeLogger volume.

**Security:** like LubeLogger, Fuelwise has no login of its own. Keep it on your LAN or VPN, or put
it behind your reverse proxy's authentication.

### Configuration

Everything about how you drive and refuel is set in the app. Infrastructure and secrets come from
environment variables (`.env`, listed in `.env.example`) or a TOML file mounted at
`/config/config.toml` (`config.example.toml` documents every option). Environment variables win.

### Without Docker

`deploy/lxc/install.sh` installs Fuelwise as a systemd service on Debian/Ubuntu (for example in
the same LXC/Incus container as LubeLogger), with the config in `/etc/fuelwise/config.toml`.
`deploy/lxc/lubelogger/` installs a pinned LubeLogger release the same way.

### External services

Fuelwise only talks to: the fuel price feeds you enable; OpenStreetMap services (map tiles,
Nominatim address search, the OSRM demo router) for maps and routing; AWS Open Data terrain
tiles for heights; the AIP, FRED and Frankfurter public data for the wholesale trend; Google's
favicon service for brand logos. Set `FUELWISE_CONTACT` so OSM can reach you, as their usage
policies ask, and point the map URLs at your own caches if you use it heavily.

## What it does

* **Prices:** NSW FuelCheck (NSW and TAS), Queensland Fuel Prices API, WA FuelWatch (no key).
  Adding a state means writing one class in `fuelwise/providers/`. SA runs on the same
  Informed Sources platform as QLD: reuse `QLDProvider` with a different `base_url`.
* **Discounts:** coupon/docket/membership style.
  * Scope: a brand, one station, or any station.
  * Value: c/L, % or $ off the fill.
  * Conditions: min spend, min litres, max litres covered, fuels, weekdays, valid dates.
* **Preferred fuel with a price tolerance.** *Fuels accepted* is in preference order (e.g. `PDL,DL`).
  At a station selling both, Fuelwise picks the first-listed fuel unless it costs more than
  *Buy the preferred fuel if within (%)* over the other (default 2 %). Stations selling only
  one of them are priced on that one. The same choice is used in the plan, the trip check,
  Near me, the navigator, and when pricing fill-ups detected by OBD2.
  * Uses: unlimited (memberships) or N uses (dockets), with a **Used one** button.
  * Stacking: at most one non-stackable discount per fill, with stackable ones added on top.
* **Trips:**
  * *Regular* trips run on weekdays, e.g. a commute.
  * *Special* trips run on a date or date range, e.g. a road trip.
  * Waypoints are clicked on a map. Stations within the detour distance of the route count
    as options on those days. Long trip days get extra en-route stops.
* **Vehicle model from LubeLogger:**
  * Consumption comes from full-to-full fills. Outliers such as a missed fuel-up are dropped
    and flagged.
  * km/day comes from the odometer over the last 90 days.
  * The tank level is estimated from the last full fill plus later fills and driving. You can
    correct it with a manual reading in %/L.
* **Forecasting:** builds a daily median per market (state + fuel, near home) from its own
  collected history.
  * Detects **price cycles** (troughs, period, swing) and projects the average cycle shape,
    e.g. "restoration expected in 2 days".
  * Without a cycle it falls back to a day-of-week effect plus a damped trend.
  * WA's published "tomorrow" prices are used as-is.
  * Expect useful cycle forecasts after **4 to 6 weeks** of polling. Until then it plans on
    current prices.
* **Planner:** a dynamic program over the next N days (default 10).
  * Minimises spend + a per-stop cost.
  * Keeps the reserve.
  * Values leftover fuel and unspent coupons at typical prices, so it neither runs dry nor
    burns a docket on a 20 L top-up.
  * Output: today's action (fill now / wait), the planned fills, a tank projection, the
    cheapest stations now after your discounts, and the estimated saving against "fill up at
    a typical price whenever low".

## Navigator (`/nav`)

A full-screen route planner and turn-by-turn navigator at `/nav`. On a phone, use *Add to Home Screen*; it installs as
an app (manifest + service worker) and keeps the screen on while navigating.

* **Where to:** saved locations as one-tap chips, or search (saved locations first, then
  OpenStreetMap Nominatim). Starts from your GPS position (Home if there's no fix yet).
* **Plan:** the road route (OSRM) plus the cheapest set of fuel stops for *this* vehicle:
  fuel level, tank, reserve, consumption (towing-aware) all come from the planner/LubeLogger.
  A dynamic programme over (station, litres) weighs pump price after your discounts, detour
  fuel, an $8-per-stop time cost, a soft penalty for running under the reserve, and the value
  of fuel left at the destination. Stops are then routed through, so directions include them.
* **Preview:** ETA, drive time, distance, fuel on arrival, a fuel-level chart along the trip,
  each stop with litres to buy, cost and ETA. Adjust the starting fuel level, towing and the
  minimum fuel on arrival, then re-plan.
* **Drive:** next-manoeuvre card with distance, spoken prompts (en-AU), car marker with
  heading, follow mode (pan away to look around, ◎ to recenter), live ETA, remaining km and an
  estimated fuel gauge. Leaving the route re-plans from where you are, using the fuel you have
  now. At each fuel stop it asks what you filled and saves the reading for the planner.
* **Night mode** (default) darkens the map tiles. Tiles come from the configured tile URL like the
  rest of Fuelwise.
* **Testing:** `/nav?sim=40` adds a ▶ button that drives the planned route at 40× speed.

Routing uses the public OSRM demo server: fine for personal use, but it is a shared service,
so the navigator only asks for a route when you choose a destination or go off-route
(at most every 20 s).

## Wholesale trend (price predictor)

Pump prices follow the **terminal gate price** (TGP), the wholesale price at the fuel terminal,
about a week later; the TGP follows refined-product and crude prices. Every 6 hours Fuelwise
downloads:

* AIP's daily average TGPs for diesel and unleaded in each capital city (2004 onwards),
* Brent crude (daily spot) from the US EIA, and AUD/USD history from Frankfurter (ECB rates),

and fits, per city and product, a small model of next week's TGP move from the last week's move
in crude (A$ c/L incl. GST) and in the TGP. It is scored on the most recent two years it wasn't
fitted on: it called the direction right ~78–79 % of the time when both the forecast and the
actual move were at least 1 c/L, with a typical error of 5.4 c/L (diesel) vs 6.7 c/L for
"no change". The pump outlook is half of last week's TGP move (still passing through) plus 60 %
of next week's expected move, plus 40 % of the gap between today's retail margin over TGP and
its usual level once there are 10+ days of collected price history for that state.

Where it shows up: *Prices → Wholesale trend* (per city, with the TGP and crude charts and the
track record), a line on the Plan tab, and in the planner itself: when the outlook is medium or
high confidence, forecast prices drift by the expected move over the next 7 days (so "wait"
vs "fill now" accounts for it). Petrol in the cycling cities still mostly follows the retail
price cycle, which the cycle model handles; the wholesale trend shifts its level.

The city defaults to the capital nearest your position (home if the browser can't get one), and
the fuel picker takes any mix of Diesel, ULP 91, E10, P95 and P98. Premium diesel has no card of
its own: it has no separate wholesale series and moves with diesel day to day (in NSW the gap
held at 3 c/L), so the diesel card quotes today's premium-diesel gap instead.

API: `GET /api/wholesale[?city=Sydney|lat=&lon=|state=NSW|fuels=DL,U91|vehicle_id=1]`, `POST /api/wholesale/refresh`.

## Upcoming drives

*Plan → Upcoming drives* takes journeys you know are coming: "Sydney → Newcastle tomorrow and
back, Sydney → Brisbane next Monday". Leave *From* blank and the drive starts where the car will
be (the end of the previous planned drive, else its latest GPS position, else home). When you
save, Fuelwise fetches the road route once and works out how hilly and fast it is with the same
fuel model as the navigator, then the planner:

* follows the car: each drive is split into pieces of about a fifth of a usable tank, and only
  stations near the road at that point (or in the town you leave from) are offered there,
* moves the car's base to each destination, so days in between use stations near where the car
  actually is, and regular trips only count on days it is near home,
* looks far enough ahead to cover the last drive (up to 28 days),
* then picks, as always, the cheapest set of fills that keeps you above the reserve, using price
  forecasts and your discounts.

*Planned fills* then reads e.g. "Tomorrow · in Sydney, before leaving: 30 L at …" and
"Mon 28 Dec · on the way to Brisbane, ~414 km in: fill (~80 L) at …". Drives drop off the list
once their date (or return date) has passed.

API: `GET /api/planned-drives?vehicle_id=1`, `POST`/`PUT /api/planned-drives[/{id}]`
`{date, depart?, from_name?, from_lat?, from_lon?, to_name, to_lat, to_lon, round_trip, return_date?, return_depart?, towing?}`,
`DELETE /api/planned-drives/{id}`.

## Android app

`android/` is a small native app (no Google Play services) with four tabs: **Plan** (the Fuelwise web app),
**Navigate** (`/nav`, keeps running while you switch tabs, with spoken directions through Android's
text-to-speech and the screen kept on), **LubeLogger** (its address comes from `[lubelogger] public_url` /
`FUELWISE_LUBELOGGER_PUBLIC_URL`, or type it in) and **Logger**, which logs every drive without you touching it:

* **Starts by itself** when the phone connects to a car's Bluetooth head unit you've linked to a vehicle, and
  ends a few minutes after it disconnects (so a fuel stop doesn't split the trip). A new car's head unit
  triggers a "which vehicle is this?" notification.
* **GPS every second** while driving; parked with the radio on it drops to one fix every 15 s.
* **OBD2 if the car has an adapter** (classic Bluetooth ELM327, or BLE ones such as Veepeak OBDCheck BLE):
  speed, rpm, fuel rate (PID 5E; petrol cars fall back to MAF), fuel level, coolant, voltage, odometer.
  Cars that don't report fuel level on PID 2F can use a custom request and formula (e.g. older Toyota
  diesels). Without an adapter Fuelwise estimates the fuel from the route, hills, speed and load.
* **Offline first**: trips are queued on the phone and uploaded when Fuelwise is reachable
  (`POST /api/app/upload`), so it works when the server is only reachable at home or over a VPN.

Uploaded trips become drives in the Drives tab (they take priority over HA phone trackers for the same
time), with measured litres from the fuel-rate PID when available; fuel-level readings feed the planner
and fill-up detection like the other OBD2 sources. If `[torque] key` / `FUELWISE_TORQUE_KEY` is set, the app
must send it (Device key field).

Build: `cd android && ./gradlew assembleRelease` (JDK 17, Android SDK 35). Signing comes from
`android/keystore.properties` (`storeFile`, `storePassword`, `keyAlias`, `keyPassword`; not in git) or the
`FUELWISE_KEYSTORE*` environment variables; without them the release APK is unsigned.

Setup on the phone: install the APK, enter the Fuelwise address and press Connect, grant permissions
(location *Allow all the time*, nearby devices, notifications) and battery *Unrestricted*, pick the vehicle
for each car head unit, and optionally the OBD2 adapter per vehicle. "Allow background start" pairs the head
unit as a companion device, which lets Android 12+ start trips from the background; "Keep watching"
(default) keeps a quiet notification so the app is never killed. On Samsung phones also add Fuelwise to
*Never sleeping apps*.

## Live vehicle data (OBD2)

Fuelwise can use the **real fuel level** from an OBD2 adapter instead of estimating it, spot
**fill-ups** and log them to LubeLogger priced from the station you were at, and **measure
consumption** (towing and not) from the readings. Both of these work; pick per vehicle in
*Settings → Live vehicle data (OBD2)*:

| | Cheap Bluetooth ELM327 + Torque Pro | WiCAN |
|---|---|---|
| Hardware | any ELM327 Bluetooth adapter (~$15–30) | MeatPi WiCAN / WiCAN Pro |
| Needs | an Android phone with Torque Pro running while driving | Wi-Fi at home, or your phone's hotspot on the road |
| Path | Torque Pro *web upload* → `…/api/torque` → Fuelwise, which also publishes the readings into Home Assistant | WiCAN → MQTT → Home Assistant sensors → Fuelwise reads them every minute |

**Home Assistant connection** (needed for both): in HA, *your profile → Security → Long-lived
access tokens → Create*. Put it in `/etc/fuelwise/config.toml`:

`FUELWISE_HA_URL=https://homeassistant.example.com` and `FUELWISE_HA_TOKEN=<the token>` in
`.env` (or `[homeassistant] url`/`token` in the config file), then restart Fuelwise.

**Torque Pro (Bluetooth):** in Fuelwise choose *Torque Pro upload*, save, and copy the URL it
shows (`https://<your fuelwise>/api/torque?vehicle=1`) into Torque Pro → *Settings →
Data Logging & Upload → Webserver URL*, with *Upload to webserver* on, and add the fuel level
(and odometer, if your car exposes one) to the logged PIDs. The phone must reach Fuelwise when away from
home (a VPN, or the reverse proxy). Readings appear in HA as `sensor.fuelwise_vehicle_1_*`
(fuel level, litres, odometer, speed, coolant, RPM, adapter voltage) and
`device_tracker.fuelwise_vehicle_1`. Those entities are re-created on each upload; they don't
survive an HA restart until the next drive. Optional: set `FUELWISE_TORQUE_KEY` (or `[torque] key`) and add
`&key=…` to the URL.

**WiCAN:** set it up with its Home Assistant (MQTT) integration so the fuel-level sensor appears
in HA. In Fuelwise choose *Home Assistant sensors*, press *Load HA entities*, and pick the fuel
level (and odometer / a location tracker such as your phone, used to price fill-ups).

**Any other source:** `POST /api/vehicles/{id}/telemetry {"fuel_pct": 41, "odometer": 285400,
"lat": …, "lon": …}`, for example from an HA automation.

How the data is used:

* Readings are smoothed over 10 minutes, preferring readings taken while stopped, because fuel
  sloshing makes the sender jumpy. The settled level replaces the planner's estimate (the plan
  shows "OBD2 reading") and the navigator's gauge while driving.
* A rise of at least 8 % of the sensor's range (and 8 L) is a **fill-up**. It is matched to the
  station within 350 m (needs a location), priced from that station's price history at that
  moment after your discounts, and shown on the Plan tab to check and **log to LubeLogger**
  (tagged `fuelwise-obd`, plus `towing` when towing).
* *Sensor's 100% = litres*: what the sensor measures when it reads full. Set it to the main
  tank's size if the vehicle has a sub tank the sender can't see (e.g. 150-series Prado with
  87 L main + 63 L sub). Fills into the sub tank won't be detected, so check litres against the
  receipt.

**Toyota 150-series Prado (1KD diesel) notes:** the standard fuel-level PID (`2F`) is usually not answered by
Toyota diesels of this age. The level is read from the instrument cluster with a Toyota
enhanced PID added as a custom PID in Torque Pro or the WiCAN. Find one that's confirmed for
the 150 series and check it against the dash gauge before trusting it. Once a custom PID
uploads, Fuelwise lists it in the *Torque fuel PID* menu with its live value.

## Maps

Map tiles come from OpenStreetMap by default. Point `FUELWISE_TILE_URL` (or `[maps] tile_url`) at
your own tile cache to go easy on OSM's servers; if it can't be reached the browser switches to
`fallback_tile_url`, so maps never go blank. Heights for the fuel model use Terrarium tiles
(`terrain_url`, AWS Open Data by default).

## Fuels and preferences per vehicle

Settings → Vehicle → **Fuels**: tick the fuels the vehicle can take (only diesel fuels for a
diesel, petrol/LPG for a petrol car), order them favourite first, and give each one an allowance:
how many c/L more you'll pay for it over the fuel below it. For example PDL +3 over DL, or
P95 > P98 > U91 > E10 with +2, +5, +1. Allowances add up down the list (P95 is "worth" 8 c/L
more than E10 in that example).

Everywhere a choice is made (which fuel at a station, which station on a trip, the home plan,
Near me, the navigator's stops) Fuelwise compares price minus allowance. Costs shown are always
the real pump cost. The old single "% for the first fuel" setting still works until you save the
new list (1 % ≈ 2.2 c/L).

## Several vehicles, one default per device

Settings → **Add a vehicle** creates it in LubeLogger and sets its tank, fuels and a typical
L/100km (used until two full fills measure the real figure). Vehicles added directly in
LubeLogger appear too; set their tank in Settings.

Each phone or browser remembers its own default vehicle (browser storage, nothing on the server):
pick the vehicle in the top selector (planner) or next to the gauge (navigator) and tap ☆ → ★.
Switching without starring only lasts for that visit. A link with `?vehicle=ID`, e.g.
`/nav?vehicle=2` saved as a home-screen shortcut, also sets that device's default.

## Hills, speed and trailers (navigator fuel model)

The navigator doesn't use a flat L/100km. For each ~200 m of the route it works out the energy
for rolling resistance, air drag at OSRM's expected speed, climbing (from terrain heights),
speeding up again after turns, roundabouts and town stops, and engine running losses. Downhill
coasting is free but gives nothing back. The result is scaled so a standard mix (half highway at
100 km/h, half town) for the vehicle alone matches its measured L/100km from LubeLogger, so the
physics only decides the *differences*: flat highway vs hills vs town vs trailer.

- **Heights**: Terrarium tiles (Tilezen/Mapzen joerd, AWS Open Data) from `terrain_url`
  (a caching proxy if you have one), falling back to AWS directly. Zoom 12 for trips under 250 km,
  11 up to 800 km, 10 beyond. Decoded with the standard library and kept in memory.
- **Vehicle**: mass as driven (default 2,600 kg) and drag area Cd×A (default 1.05 m²) in
  Settings → Vehicle.
- **Trailers** (Settings → Vehicle → Trailers): type, usual loaded mass, width and height. Drag
  is estimated from the type and how far the trailer sticks out above the vehicle (an enclosed
  trailer taller than the car is worst; a wire cage lets air through), or set Cd×A yourself. The
  list shows the estimated extra fuel on the highway, in town and climbing.
- **Towing**: the 🚛 button asks which trailer. The navigator preview has a trailer selector.
  With a trailer selected, its physics estimate replaces the flat "towing %" in the home planner
  too. Fill-ups logged while towing still measure the real penalty and take over as towing km
  build up (fully at 1,000 km).
- The preview shows litres for the drive, the difference from your flat average, metres of
  climbing and the fuel the trailer adds. The fuel chart and the live gauge follow the hills.

## Speed limits

Posted limits come from static z12 tiles built monthly from OpenStreetMap (`tools/maxspeed/`,
see `docs/maxspeed-tiles.md`); set `FUELWISE_MAXSPEED_URL` to where you serve them. Off until set. Fuelwise uses them to:

- base towing hill speeds on the sign rather than OSRM's guess (`limits` and `speed_profile` in a plan);
- show the current limit in the navigator (red-ringed sign, orange in a school zone while it applies,
  your speed in red when more than 3 km/h over) on and off the planned route (`GET /api/speed-limit`);
- learn towing speeds against the sign the driver actually reads;
- report time spent over the limit per drive.

Untagged residential streets count as 50 km/h (the Australian built-up default). School-zone times come
from `maxspeed:conditional`.

## Drives (what was actually driven)

The **Drives** tab is a log of every drive, built from phones' locations in Home Assistant (companion app,
`device_tracker.*`, polled every 15 min; the first run reads HA's last ~10 days) and from navigator sessions
(1 Hz fixes, including side trips off the planned route; they replace the phone's ~30 s fixes for that time).

- **Splitting**: a drive ends when the phone stays within 150 m for 2½ min (school drop-offs are short),
  or goes quiet for 15 min without moving. Walks and a parked phone's GPS wander are dropped (needs two
  fixes ≥ 25 km/h).
- **Roads driven**: the drive is routed through its own fixes (accurate ones every ≥ 120 m, coarse network
  fixes only across gaps), so diversions and side trips count; fixes that would force an impossible loop
  (GPS jumping to a parallel road) are dropped. Distance, climb and the speeding share come from that path.
- **Fuel**: the same physics as the planner (hills from terrain tiles, OSRM speeds scaled to the time
  actually spent moving, the trailer if a towing period covers the drive), times the vehicle's calibration,
  priced at the median of its last three fills.
- **Vehicle**: the navigator session's vehicle, else the phone's "usually in" vehicle. Change any drive,
  or mark it "not driven by us" to leave it out.
- **Places** (fuzzy): drive ends within 250 m are one place, whose centre drifts to the average of its visits,
  so the car park near the school becomes the place, not the school's address. Named from saved locations,
  HA zones, then OpenStreetMap (Nominatim, one request a second; "Parking near X School" when a school is
  the nearest thing). Rename or merge places (`PUT /api/places/{id}`, `POST /api/places/{id}/merge/{into}`).
- **Regular routes**: place pairs driven between at least twice (either way) with counts, usual days and
  departure times; "regular" once seen 4+ times over 2+ weeks. **Make regular trip** creates the locations,
  the pair (with road route) and a regular trip, so the refuel planner counts it.
- **Efficiency**: litres bought between full fills vs the model's litres for the drives in between, scaled
  to the odometer distance when the log saw 70–130 % of it. A ratio above 1 means the vehicle uses more than
  the model (`GET /api/efficiency?vehicle_id=`).
- **Reports**: drives, km, hours, estimated litres and cost, towing km and over-the-limit share by month
  (`GET /api/drives-report`).

Sources: `GET/PUT /api/tracks/sources` (`[{entity, vehicle_id, bound}]`), refresh now with
`POST /api/drives/refresh`. Tip: the HA companion app's high-accuracy mode while connected to the car's
Bluetooth gives second-by-second tracks.

## Destinations in the navigator

Save as many locations as you like (Settings → Locations, or **☆ Save** on the navigator's route preview
after searching an address). Each can have other names to find it by ("Gran's, Nan's place"), an icon, and
a pin setting: *suggest when likely* (default), *always pinned*, or *search only*.

- **Suggested chips** under "Where to?" are ranked from history: past departures to each place (drive-log
  arrivals and trips started in the navigator) weighted by the same weekday (other weekdays a third,
  weekend vs weekday little), time of day within about an hour, recency (45-day half-life) and leaving
  from where you are now. So School shows on school-day mornings and afternoons, the Monday place on
  Monday evenings. Where you already are (within 400 m) is never offered; Home is always a candidate when
  you're away; far places drop unless history says otherwise. Chips show why ("Weekdays ~8:10").
  Visited places that aren't saved yet show up too (🕘) once you keep going there.
- **Typing** searches saved locations and visited places instantly, on this server only (word prefixes,
  aliases, initials, small typos), likeliest first; the OpenStreetMap address search runs only when you
  press Go / Enter or tap "Search the map".

API: `GET /api/destinations/suggest?lat&lon`, `GET /api/destinations/search?q&lat&lon`,
`POST /api/destinations/chosen`.

## Locations, pairs and trip check

* **Settings → Locations**: named places. Set each by address search (OpenStreetMap Nominatim) or a
  map click. One location is **Home**, which centres "stations near home" and the price-cycle market.
* **Settings → Location pairs**: a route between two locations, with optional via points.
  **Get road route** fetches the real driving route from the public OSRM server and stores it
  simplified, so "stations on the way" follows actual roads. Trips can pick a pair in either
  direction instead of listing waypoints.
* **Plan → Trip check**: pick a pair and enter your range left. You get every station along the
  route with its distance, which ones are within safe range (range minus a 15 % / 10 km buffer), the
  recommended stop, and warnings for long stretches with no fuel.

Address search and road routing contact external OpenStreetMap services, and only when you press
the button.

## Getting API access

| Source | How | Config |
| --- | --- | --- |
| **NSW + TAS** | Sign up at <https://api.nsw.gov.au>. Create an app and subscribe it to the **Fuel API** product (free plan). Copy the app's **API key** and **API secret**. | `[providers.nsw] api_key`, `api_secret` |
| **QLD** | Go to <https://www.fuelpricesqld.com.au> and register as a **data consumer**. Accept the terms. The **subscriber token** arrives by email. | `[providers.qld] token` |
| **WA** | Nothing: the public FuelWatch RSS | `[providers.wa] enabled = true` |

The NSW free plan is rate limited, so Fuelwise does one full pull a day and fetches only
price changes every 30 minutes.

## Reverse proxy (https)

Phones only give a web page GPS over https, and LubeLogger's dashboard widget needs Fuelwise on the
same scheme as LubeLogger. Caddy example:

```caddy
fuelwise.example.com {
    reverse_proxy fuelwise:5080
}
```

### LubeLogger dashboard card

1. LubeLogger → `/setup` → **Custom Widgets: Enabled** (restarts LubeLogger's config).
2. Settings → **Custom Widgets** → paste `widget/lubelogger-custom-widget.html`.

### Home Assistant

With `FUELWISE_HA_URL` and `FUELWISE_HA_TOKEN` set, Fuelwise pushes these sensors into Home Assistant every
5 minutes (no YAML needed; after an HA restart they reappear within 5 minutes):

| Sensor | State (attributes) |
| --- | --- |
| `sensor.fuelwise_<model>_fuel_level`, `_fuel`, `_range` | %, litres, km per vehicle (`prado`, `corolla_ascent`…) |
| `sensor.fuelwise_<model>_advice` | Wait / Fill now (headline, next fill date, station, litres, price, warnings) |
| `sensor.fuelwise_{diesel,petrol}_average` | median c/L within the home radius (stations, lowest, highest) |
| `sensor.fuelwise_{diesel,petrol}_best_nearby` | cheapest c/L near home (station, brand, address, km, latitude/longitude) |
| `sensor.fuelwise_{diesel,petrol}_best_on_route` | cheapest along today's regular/special trips (trip, station) |
| `sensor.fuelwise_{diesel,petrol}_outlook` | expected change over 7 days in c/L (direction, confidence, text, cycle restoration) |
| `sensor.fuelwise_next_bill`, `_bills_due` | next registration/insurance/… date; count due in 60 days (items) |
| `sensor.fuelwise_service_due` | LubeLogger service/part reminders due within 30 days or 1,000 km (items, all) |

A ready-made dashboard tab: `GET /api/ha/dashboard` returns a *sections* view using only built-in cards.
In HA open your dashboard → ✏️ → ⋮ → *Raw configuration editor* and add it under `views:` (JSON is valid
YAML). `GET /api/ha/sensors` previews what is pushed; `POST /api/ha/push` pushes now; setting `ha_sensors`
to `0` turns pushing off.

The older REST-sensor route still works:

`GET /api/summary` returns compact JSON per vehicle:

```yaml
rest:
  - resource: https://fuelwise.example.com/api/summary
    scan_interval: 900
    sensor:
      - name: Refuel advice
        value_template: "{{ value_json[0].action }}"
        json_attributes_path: "$[0]"
        json_attributes: [headline, level_pct, range_km, next_fill, estimated_saving]
```

## API

| Method | Path | |
| --- | --- | --- |
| GET | `/api/recommendation?vehicle_id=1` | full plan |
| GET | `/api/summary` | compact, all vehicles |
| GET/PUT | `/api/settings` | home, radius, horizon, stop cost… |
| GET | `/api/vehicles`; PUT `/api/vehicles/{id}/settings`; POST `/api/vehicles/{id}/level` | |
| CRUD | `/api/discounts`, POST `/api/discounts/{id}/use` | |
| CRUD | `/api/trips` | |
| CRUD | `/api/planned-drives` | upcoming one-off drives (see above) |
| GET | `/api/stations?q=&fuel=`, `/api/history?station_id=&fuel=`, `/api/brands`, `/api/status` | |
| POST | `/api/poll/{nsw\|qld\|wa}` | poll now |
| GET/POST | `/api/torque?vehicle=1[&key=]` | Torque Pro web upload (replies `OK!`) |
| GET | `/api/vehicles/{id}/telemetry`; PUT `/api/vehicles/{id}/telemetry-config`; POST `/api/vehicles/{id}/telemetry` | OBD2 data |
| GET | `/api/fills`; POST `/api/fills/{id}/log`, `/api/fills/{id}/dismiss` | detected fill-ups |
| POST | `/api/nav/plan` `{origin:[lat,lon], dest:[lat,lon], dest_name, vehicle_id?, level_litres?, towing?, trailer_id?, arrive_min_pct?}` | route + fuel stops + turn-by-turn steps + `fuel_curve`/`energy` |
| POST | `/api/vehicles` `{year, make, model, plate?, fuel: petrol\|diesel, tank_litres, fuels?, consumption_guess?, mass_kg?}` | add a vehicle (LubeLogger + settings) |
| CRUD | `/api/trailers` (GET `?vehicle_id=` adds estimated extra fuel) | trailer profiles |
| POST | `/api/vehicles/{id}/towing` `{on, factor?, trailer_id?}` | towing on/off |

There is no auth, the same as LubeLogger itself. Keep it on the LAN or put it behind the
proxy's auth.

## Development

```bash
pip install -r requirements.txt pytest
python3 -m pytest -q
FUELWISE_DB_PATH=./dev.db FUELWISE_CONFIG=./config.toml uvicorn fuelwise.app:app --reload --port 5080
```

### Towing speed on hills

OSRM's times assume the speed limit. With a trailer the navigator slows the rig where the terrain says it
can't hold it: `hill_drop_kmh` under the limit on hilly road (mean grade over ~2 km above 2.5 %, or
descents steeper than 4 %), growing to `steep_drop_kmh` under on climbs from 4 % to 8 % (40 = 70 in a 110
zone). Both are set per trailer (blank = from its mass: 15/40 for 1000 kg+, 5/20 from 500 kg). The slower
speeds feed the fuel model (less drag) and push back stop ETAs and arrival; the planner shows the extra
minutes. Below 60 km/h the limit, not the hill, sets the pace.

### Learning towing speeds from real drives

While driving a planned route, the navigator logs each GPS fix (speed, altitude, accuracy) next to what
the plan expected at that spot: OSRM's road speed, the predicted speed and the terrain grade
(`POST /api/drive-log`, batched every 30 s, kept for `history_days`). Off-route fixes, the simulator and
fixes under 30 km/h (traffic, stops) don't count. Per trailer, the median shortfall against the road speed on
flat, hilly and steep (6 %+) open road gives measured hill and steep-climb drops; the trailer card shows them
with **Use these**. Not-towing drives are logged too, as a baseline. `localStorage.fuelwise_drivelog = 'off'`
stops logging on a device. Logging only runs while the navigator is open on screen (browser limits).

## Running costs, invoices and reports

The **Costs** tab records everything besides fuel: service, repairs, tyres, parts, registration, CTP, insurance,
roadside cover, inspections, tolls, parking, finance, fines. Each cost can have line items (part / labour / fee,
part number, qty × unit price) and attached invoices (JPEG/PNG/WebP/PDF, stored in `/var/lib/fuelwise/files`).

* Renewals (rego, CTP, insurance, roadside) carry a cover period; ones due within 30 days or expired show on the
  Costs tab and as warnings on the Plan tab.
* **Reminders** (Settings → Renewal reminders): steps in days before expiry (default `30,7,1`, or per renewal),
  each sent once on every chosen channel: an in-app popup (until dismissed; "Renewed: record it" prefills the next
  cover period), email via `[smtp]`, and phone notifications through Home Assistant's `notify.mobile_app_*`.
  Sent from the configured hour of day; an expiry notice follows if nothing newer is recorded.
* Every cost is mirrored into LubeLogger (service/repair/upgrade/tax record) with the line items in its notes, so
  LubeLogger stays complete. Deleting in Fuelwise deletes the copy (and LubeLogger's auto odometer reading).
* The report combines LubeLogger fill-ups with these costs: monthly stacked chart, totals by category, $/month,
  $/km. Renewals can be spread over their cover period.
* **Scan invoice** sends a photo (shrunk to 1800 px in the browser) or PDF (pages rendered with `pdftoppm`) to a
  vision model, straight to Ollama or through an OpenAI-style queueing proxy, and
  prefills the form for checking. Configure in `config.toml` (see `config.example.toml` for scheduler mode):

```toml
[ai]
url = "http://ollama-host:11434"   # blank = scanning off
model = "qwen2.5vl:7b"
num_ctx = 8192
keep_alive = "2m"
timeout_s = 180
```

| API | |
|---|---|
| `GET/POST /api/costs`, `GET/PUT/DELETE /api/costs/{id}` | costs with `items[]` |
| `POST /api/costs/scan` | `{filename, mime, data(base64), vehicle_id}` → stored file + draft |
| `POST /api/costs/{id}/files`, `GET/DELETE /api/files/{id}` | attachments |
| `GET /api/renewals`, `GET /api/report?vehicle_id&months&spread`, `GET /api/fuel-log?vehicle_id` | |
| `GET/PUT /api/notify/settings`, `POST /api/notify/test` | reminder steps, email, HA phones |
| `GET /api/notifications`, `POST /api/notifications/dismiss` | in-app renewal popup |

## Licence

Fuelwise is free software: you can redistribute it and/or modify it under the terms of the GNU
Affero General Public License, version 3 (see `LICENSE`). If you run a modified version for other
people over a network, you must offer them its source; the app's footer links to `source_url`.

Map data © OpenStreetMap contributors (ODbL). Fuel prices © their state publishers; follow each
feed's terms. Brand names and logos belong to their owners and are shown only to identify stations.
