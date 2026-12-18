# TradingView alert payload (webhook schema)

POST JSON to `https://<public-host>/webhook` (TradingView: Alert > Notifications > Webhook URL). Max 16 KB.
TradingView cannot send custom headers, so the shared secret travels **in the payload** (`secret`). It is checked with a
constant-time compare, never logged, and stripped before the payload is journaled. The value lives in
`/workspace/trading/engine/.env` as `WEBHOOK_SECRET`.

| field | type | required | notes |
|---|---|---|---|
| secret | string | yes | must equal WEBHOOK_SECRET |
| strategy_id | string (1-64) | yes | e.g. S1_ORB, S2_VWAP_MR, S3_TREND_PB. Positions are tracked per (strategy_id, symbol) and owned by the strategy that opened them; exit/flatten only close that strategy's own position |
| symbol | string | yes | MES or MNQ. Also accepts MES1!, CME_MINI:MNQ1!, MESH2027, MNQZ6 |
| action | entry_long, entry_short, exit, flatten | yes | flatten with symbol "ALL" (or any non-MES/MNQ value) closes everything |
| qty | int 0-50 | no (1) | the engine may size **down** (never up) to fit the risk guards |
| entry | number | entries | reference/entry price (e.g. {{close}}); simulated fill = entry +/- 1 tick |
| stop | number | entries (required) | absolute stop price, must be on the losing side of entry |
| target | number | no | absolute target price |
| price | number | no | current price; used to price exit/flatten fills (strongly recommended on exits) |
| timestamp | string | recommended | {{timenow}} (ISO-8601 UTC) or epoch s/ms. Alerts older than 90 s are rejected as stale |
| alert_id | string | no | dedupe key. Without it, dedupe uses strategy+symbol+action+timestamp+entry+qty |
| comment | string | no | free text |

Unknown fields are accepted and ignored. Strings like "NaN", "", "0", or unsubstituted {{...}} in a price field are treated as missing.

**Legacy Pine format** (what `/workspace/trading/pine/s*.pine` `f_json()` emits today) is also accepted:
`event` (entry/exit/flatten) + `side` (buy/sell) + `price` map onto action/entry. Those scripts must **add the secret**
(e.g. an `input.string` "Webhook secret" concatenated as `"secret":"..."`). Their `bar_time` is the bar open time, so it is not
used for staleness. Adding `"timestamp":"' + str.format_time(timenow, "yyyy-MM-dd'T'HH:mm:ssZ", "UTC") + '"` turns the stale-alert guard on.

## Responses
`200 {"status":"accepted"|"rejected"|"ignored", "reason":..., ...}` for every authenticated, well-formed alert (rejections are risk
decisions, journaled). `401` bad secret, `400` not JSON, `422` schema error, `413` too large.

## Example alert messages

Entry (Pine `alert()` or `strategy.entry(..., alert_message=msg)` with the alert Message set to `{{strategy.order.alert_message}}`):
```json
{"secret":"<WEBHOOK_SECRET>","strategy_id":"S1_ORB","symbol":"{{ticker}}","action":"entry_long","qty":2,
 "entry":{{close}},"stop":7040.25,"target":7058.75,"timestamp":"{{timenow}}"}
```
Exit (send when the TradingView strategy's bracket or exit rule closes):
```json
{"secret":"<WEBHOOK_SECRET>","strategy_id":"S1_ORB","symbol":"{{ticker}}","action":"exit","price":{{close}},"timestamp":"{{timenow}}"}
```
Flatten everything:
```json
{"secret":"<WEBHOOK_SECRET>","strategy_id":"S1_ORB","symbol":"ALL","action":"flatten","timestamp":"{{timenow}}"}
```
Pine v6 builder (stop/target computed in the script, so they must be built into the string; `{{...}}` placeholders do not work inside `alert()`):
```pine
secret = input.string("", "Webhook secret")
f_msg(string act, float stp, float tgt) =>
    '{"secret":"' + secret + '","strategy_id":"S1_ORB","symbol":"' + syminfo.root + '","action":"' + act +
     '","qty":' + str.tostring(qty) + ',"entry":' + str.tostring(close, format.mintick) +
     (na(stp) ? '' : ',"stop":' + str.tostring(stp, format.mintick)) +
     (na(tgt) ? '' : ',"target":' + str.tostring(tgt, format.mintick)) +
     ',"price":' + str.tostring(close, format.mintick) +
     ',"timestamp":"' + str.format_time(timenow, "yyyy-MM-dd'T'HH:mm:ssZ", "UTC") + '"}'
alert(f_msg("entry_long", stopPx, tgtPx), alert.freq_once_per_bar)
```
