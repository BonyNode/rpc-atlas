# RPC Atlas

An open, on-chain registry of public Gno.land endpoints (RPC, websocket, gnoweb, indexers) and their health, as measured by independent probers. Everything lives in a Gno realm: the list, the measurements and the verdicts. Wallets and apps can ask the realm which endpoints are live right now.

## How it works

- **Anyone lists an endpoint**: `Register(chainID, kind, url, label)`. The lister's address is shown next to it. Only the lister can `Remove` it. Each address can list at most 20 endpoints.
- **Validator badge.** ✅ next to a lister means the lister is the operator address of a profile in `r/gnops/valopers`, and that profile's signing address is in the current validator set (`r/sys/validators/v0`). A valoper profile alone is not enough, because anyone can register one.
- **Anyone probes**: `Probe(id, height, latencyMs, ok)` or `ProbeBatch("id:height:latencyMs:ok;…")` for up to 50 endpoints in one transaction. Each prober has one slot per endpoint holding its latest observation, so storage does not grow over time.
- **Verdicts** come from the pure package `p/…/atlasscore`, which has its own tests. Only fresh probes count: 2000 blocks, about 2 hours on onyx-1. A chain's reference height is the median height of its answering endpoints. The verdicts are:
  - 🟢 **live**: within 20 blocks of the reference height;
  - 🟡 **lagging**: answering, but further behind;
  - 🔴 **down**: most fresh probes failed;
  - ⚪ **stale**: no fresh probe;
  - ⚫ **unknown**: never probed.
- **Read API**:
  - `LiveEndpoints(chainID, kind)` returns live URLs, fastest first;
  - `StatusOf(id)` returns a one-line status;
  - `GetSnapshot(id)` returns the full numbers;
  - `ProbeTargets()` is the list probers work from.
- **Page**: `Render("")` shows a table per chain. `Render("e/<id>")` shows each prober's latest observation of one endpoint. Both pages include transaction links.

## Use it from your app

One read-only HTTP request to any onyx-1 RPC node tells your app which endpoints are live. No key and no transaction are needed:

```python
import base64, json, urllib.parse, urllib.request

REALM = "gno.land/r/g1e8vfg5h2z2s4ejgycjgwpymgjhjcskm8rzzxgw/rpcatlas"

def qeval(expr, rpc="https://rpc.onyx.testnets.gno.land"):
    data = urllib.parse.quote(base64.b64encode(f"{REALM}.{expr}".encode()).decode())
    url = f'{rpc}/abci_query?path=%22vm/qeval%22&data={data}'
    res = json.load(urllib.request.urlopen(url, timeout=10))["result"]["response"]["ResponseBase"]
    return base64.b64decode(res["Data"]).decode()

print(qeval('LiveEndpoints("onyx-1", "rpc")'))
# (slice[("https://rpc.onyx.testnets.gno.land" string),("https://gno-onyx-rpc.bonynode.online" string)] []string)
print(qeval("StatusOf(1)"))
# ("live height=1659440 lag=0 latency=201ms probes=1/1" string)
```

From a shell: `gnokey query vm/qeval -remote https://rpc.onyx.testnets.gno.land:443 -data 'gno.land/r/g1e8vfg5h2z2s4ejgycjgwpymgjhjcskm8rzzxgw/rpcatlas.StatusOf(1)'`.

## Trust model

- Probes are claims made by the addresses that sent them. The realm cannot check them. The per-prober table on each endpoint page lets readers see who said what, and when.
- The reference height is a median, so one lying endpoint or prober cannot move it. A majority of colluding addresses (a Sybil attack) can.
- An endpoint has at most 16 prober slots. A new prober can take a slot only from a prober whose observation has already gone stale. This means a burst of new addresses cannot push out probers that are still active.
- A listing records what its lister claims. It says nothing about who operates the endpoint. Endpoints we list but do not run are labelled "community-listed".

## Prober

`prober/atlas_prober.py` uses only the Python 3 standard library. It reads `ProbeTargets()`, measures each endpoint once, and reports the results with `ProbeBatch`. Transactions are signed by `gnokey`; the script never handles keys.

| kind | what it does | ok when |
|---|---|---|
| `rpc` | `GET /status` | the node reports the listed chain id |
| `ws` | websocket `status` | the node reports the listed chain id |
| `gnoweb` | `GET` the URL | the response is HTTP 200 |
| `indexer` | GraphQL `latestBlockHeight` query | the query answers |

```sh
# measure only, send nothing
python3 prober/atlas_prober.py --realm gno.land/r/g1e8vfg5h2z2s4ejgycjgwpymgjhjcskm8rzzxgw/rpcatlas --gnokey gnokey --dry-run

# measure and report
python3 prober/atlas_prober.py --realm gno.land/r/g1e8vfg5h2z2s4ejgycjgwpymgjhjcskm8rzzxgw/rpcatlas --gnokey gnokey \
  --home <gnokey home> --key <key name> --password-file <file>
```

Run it once an hour, for example from cron or a systemd timer. A probe stays fresh for about 2 hours, so this leaves room for one missed run. At current onyx-1 prices a batch costs about 0.005 GNOT plus 0.0035 GNOT per endpoint in fees. A prober's first probe of an endpoint also pays a storage deposit of about 0.16 GNOT.

## Tests

The tests pass with Gno v1.8.0-rc.1 and v1.8.1-rc.1 tooling. onyx-1 runs v1.8.1-rc.1.

```sh
gno test ./p/atlasscore ./r/rpcatlas
```

## Deployment

- Network: Gno.land testnet `onyx-1`.
- Realm: `gno.land/r/g1e8vfg5h2z2s4ejgycjgwpymgjhjcskm8rzzxgw/rpcatlas`, page: https://onyx.testnets.gno.land/r/g1e8vfg5h2z2s4ejgycjgwpymgjhjcskm8rzzxgw/rpcatlas
- Scoring package: `gno.land/p/g1e8vfg5h2z2s4ejgycjgwpymgjhjcskm8rzzxgw/atlasscore`.
- Our prober runs once an hour from BonyNode infrastructure.

## License

Apache-2.0. BonyNode Team · support@bonynode.online
