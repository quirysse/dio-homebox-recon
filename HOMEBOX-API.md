# HomeBox DIO recon (192.168.1.50) — 2026-06-27

Read-only reconnaissance of a DIO/EasyLink HomeBox 1208A.
**No write operations were performed against the device.**

## TL;DR

The HomeBox exposes a fully unauthenticated REST API on the LAN at
`http://192.168.1.50/cgi-bin/api.cgi`. All read endpoints we tested
(`webappinit`, `getalldev`, `getrooms`, `getscenelist`, `getscene`,
`getcamlist`, `getlinklist`) return `error=0, message="SUCCESS"` without
any `X-Token`. Write endpoints (`sendcmd`, `playscene`, `setconfig`)
were **not** tested yet.

From a single `getalldev` call we recovered:

- **39 named devices** across **12 rooms** (limit: 64 devices, 12 rooms)
- **10 scenes** (5 enabled, 5 disabled) including time-scheduled ones
- All device IDs, models, room assignments, scene actions

See `homebox-state.json` and `homebox-state-summary.txt` for the
normalized view.

## Device inventory

| Aspect | Value |
|---|---|
| URL | `http://192.168.1.50/` (no HTTPS) |
| MAC | `D8:80:39:C9:33:22` (Microchip Technology OUI) |
| Firmware | EasyLink **v2.4.3** (build 2018-11-16) |
| Product model | `1208A` (EGW-LITE by edisio / easylink Lite) |
| Open ports | **80/tcp only**; everything else filtered |
| HTTP server | Microchip MLA stack with MPFS file system |
| UI tech | Static SPA, jQuery Mobile 1.3.2 (2013) |
| API auth | None observed on reads (writes untested) |
| Limits | 64 devices, 12 rooms, 10 scenes, 6 cameras |

## API surface

### Endpoint contract

```
POST /cgi-bin/api.cgi
Headers:
    Content-Type: application/x-www-form-urlencoded
    X-Token: <16-hex session token>          # default "0000000000000000"
Body (form-urlencoded):
    do=<action>
    level=<guest|front|setup>                # optional, defaults to "guest"
    <action-specific params>

Response:
    Content-Type: application/json
    X-Token: <new token>                     # client must update its cookie
    Body: {"data": {...}, "error": <int>, "message": "<string>"}
```

### Known `do` actions (extracted from `easylink.js`)

| Action | Direction | Auth on reads | Notes |
|---|---|---|---|
| `webappinit` | read | **none** | bootstrap: version, productmodel, limits |
| `getalldev` | read | **none** | RAW format, see parser below |
| `getrooms` | read | **none** | JSON list of `{rid, name, order}` |
| `getscenelist` | read | **none** | scenes index `{sid, en, name}` |
| `getscene` | read | **none** | scene detail + action list |
| `getcamlist` | read | **none** | empty for the user |
| `getlinklist` | read | **none** | empty for the user |
| `getdevstatus` | read | TBD | live state of one device |
| `getconfig` | read | TBD | K/V config; supports `item` or `group` query |
| `refreshdevstatus` | write | TBD | request status refresh |
| `setconfig` | write | TBD | write K/V config |
| `sendcmd` | write | TBD | emit RF command (devid, cmd, data, relay, repeat, delay) |
| `sendrf` | write | TBD | emit raw RF payload |
| `playscene` | write | TBD | execute a scene by sid |
| `logout` | write | TBD | invalidate session |

Response error/message values observed so far:
- `error=0, message="SUCCESS"` — happy path
- `error=3, message="API_NOT_FOUND"` — unknown `do` value
- `message="API_NOT_AUTHED"` — triggers UI redirect to login (not yet hit)
- `message="NEW_TOKEN"` — client should retry with the X-Token from response

### Authentication flow (from UI dump, not yet exercised)

Two login pages exist:

- `/front/login.html` — user hardcoded to `user`, password input
- `/setup/login.html` — user hardcoded to `admin`, password input

Both load `/js/login.js` which uses the `md5` module — passwords are
almost certainly MD5-hashed client-side before POST. The exact request
shape needs `login.js` dumped to confirm. Since our anonymous read calls
already succeed without ever touching the login flow, either no password
was configured by the user or reads are intentionally public.

## RAW payload format (`getalldev`)

The `devices` field uses a custom CSV-like format that is documented
nowhere except in `easylink.js::decode()`:

```
RAW$col1:type1,col2:type2,...|val1,val2,...|val1,val2,...|
```

For `getalldev` the header is:

```
rid:int,id:string,model:int,type:string,btv:int,fwv:int,trigger:int,
aid:string,sid:int,l:int,h:int,lact:int,hact:int,an:int,order:int,
vs:int,em:int,name:encodedstring
```

Key columns:

- `rid` — room id (joins to `getrooms.rid`)
- `id` — 10-hex-char device id: 4 bytes random base + 1 byte channel
- `model` — numeric model id (64=DIO Switch, 65=DIO Dimmer, 66=DIO Shutter)
- `type` — model code string (`DIO1111A`, `DIO1101A`, `DIO1132A`, ...)
- `name` — encoded string (see codec below)

### String codec (`EDS.encodeString` / `EDS.decodeString`)

| Source | Encoded |
|---|---|
| ` ` (space) | `_` |
| `@` | `[at]` |
| `=` | `[eq]` |
| `,` | `[sep]` |

This is what turns `"Street Shutter"` into `"Street_Shutter"` over the wire.

## Comparison with RFXCOM-captured IDs

**The HomeBox device IDs do NOT match what we captured on the RFXCOM.**

| Source | Sample IDs |
|---|---|
| RFXCOM `captured_ids.json` | `00715F02`, `0086C89E`, `02015AD2`, `0226CD7A` |
| HomeBox `getalldev` | `AABB000101`, `AABB001001`, `AABB002001`, `AABB000801` |

This is expected: DIO 433 MHz devices are typically paired against
**multiple emitters**, each emitting with its own random ID. The
RFXCOM captured the user's **physical remotes** when he was pressing
buttons; the HomeBox emits with its own random IDs assigned at pairing
time. Both sets of IDs control the same physical sockets.

**Practical consequence**: if we want the RFXCOM to be able to mimic
the HomeBox (or vice-versa), each socket needs to be re-paired with
both emitters, or the RFXCOM needs to replay the HomeBox IDs verbatim.
The cleanest path is to **let the HomeBox keep emitting** (it works
today, and it has all the random-IDs registered) and use the RFXCOM
only for receive-side work (sniffing remotes, sensors).

## Reproducing the recon

All commands run from the Pi (`nsa` @ `192.168.1.59`):

```bash
mkdir -p /home/pi/rfxcom/data/homebox_api
cd /home/pi/rfxcom/data/homebox_api
STAMP=$(date -u +%Y%m%dT%H%M%SZ)

for action in webappinit getalldev getrooms getscenelist getcamlist getlinklist; do
    curl -sS --max-time 5 -X POST -d "do=${action}" \
        "http://192.168.1.50/cgi-bin/api.cgi" > "${action}_${STAMP}.json"
done

# Then for each sid returned by getscenelist:
for sid in $(python3 -c "import json; d=json.load(open('getscenelist_${STAMP}.json')); print(*[s['sid'] for s in d['data']['scenes']])"); do
    curl -sS --max-time 5 -X POST -d "do=getscene&sid=${sid}" \
        "http://192.168.1.50/cgi-bin/api.cgi" > "getscene_sid${sid}_${STAMP}.json"
done

# Normalize:
python3 /home/pi/rfxcom/scripts/parse_homebox.py \
    --dump-dir /home/pi/rfxcom/data/homebox_api \
    --out-dir /home/pi/rfxcom/data
```

## Outstanding items

1. **Test a single write** (consent required from the user): pick one
   inconsequential device and confirm whether `sendcmd` and/or
   `playscene` require auth. Until we know this, we cannot finalize the
   integration strategy.
2. **Dump `/js/login.js`** to document the exact auth handshake (we
   already have the entry-point HTML, just not the JS that builds the
   request).
3. **Verify a control path** from HA to the HomeBox once HA is up on
   `Shakira`. The simplest custom_component is `~250 lines` of Python
   using `aiohttp` over this API.

## Files in this dump

```
data/homebox_dump/
    index.html                  SPA entry HTML
    app.js / app.js.decoded     loader (defines API_HANDLER)
    easylink.js                 core business logic (~28 KB)
    device.js                   device model definitions (~20 KB)
    md5.js, jquery.cookie.js, purl.js   third-party utils
    front_login.html, setup_login.html  login forms
    easylink-ui.css             UI stylesheet
    headers_*.txt               raw HTTP response headers

data/homebox_api/
    webappinit_<stamp>.json
    getalldev_<stamp>.json
    getrooms_<stamp>.json
    getscenelist_<stamp>.json
    getcamlist_<stamp>.json
    getlinklist_<stamp>.json
    getscene_sid<sid>_<stamp>.json   (one per scene)

data/
    homebox-state.json           normalized joined state
    homebox-state-summary.txt    human-readable per-room tree
```
