# yagna-setup

End-to-end tests of yagna 0.19.0, the release in which yagna's networking
moves from ya-relay to golem-p2p (the `p2p` net). Tests of older yagna
versions live in another repository. Linux x86_64 only.

## Release under test

`download_binaries.sh` installs the provider and requestor bundles of the
release under test and the VM runtime into `golem/downloaded`:

| variable | default |
| --- | --- |
| `YAGNA_REPO` | `scx1332/yagna-dev` |
| `YAGNA_TAG` | `pre-rel-v0.19.0-p3p0` |
| `RUNTIME_VM_TAG` | `v0.5.3` (`golemfactory/ya-runtime-vm`) |

`YAGNA_TAG` there is the only place that pins the release; the workflows and
test scripts take it from there.

## Network

The nodes run without net settings, so they use yagna 0.19.0's defaults: the
`p2p` net with the relay and directory of the dev testnet. Nodes of other
runs are on that network too, so every run uses a subnet of its own:
`YAGNA_SUBNET` (each workflow job sets it to `ci-<run id>-<attempt>[-<matrix
id>]`). Providers take it as `SUBNET`; golem-js and the examples read
`YAGNA_SUBNET`.

`examples/relay-identity-switch` runs its own relay and directory (from the
`ghcr.io/golemfactory/golem-p2p` image) and shows the settings for another
network: `YA_NET_RELAY_URLS`, `YA_NET_DIRECTORY_URLS`, `YA_NET_RELAY_CA` and
`YA_NET_P2P_BIND_ADDR`.

## Workflows

| workflow | what it checks | test accounts |
| --- | --- | --- |
| `base_same_id.yml` | two golem-js clients on one requestor identity, payments | 1 per job, 4 jobs |
| `debit_note_test.yml` | debit notes over a long activity, payments | 1 per job, 2 jobs |
| `multi_allocations.yml` | deposit and wallet allocations, two activities on one agreement | 2 per job, 6 jobs |
| `test_transfer.yml` | file upload and download through the exe-unit | none |
| `graceful_shutdown.yml` | `golemsp stop --graceful` (manual dispatch only) | none |
| `clock_skew_event_loss.yml` | regression test for golemfactory/yagna#3569 | none |
| `relay_identity_switch.yml` | a node stays reachable after it changes its default identity | none |
| `provision_account.yml` | funds 10 new test accounts and adds them to the key server; sends the ETH of up to 10 used ones back | adds 10 |

Funded workflows take test accounts (private keys) from the key server and
return them as used afterwards. Besides the dev testnet, the workflows depend
on an image registry for the VM images, a Hoodi RPC and, for provisioning, the
Golem Hoodi faucet. Repository secrets:

* `PRIVATE_KEY_SERVER_KEY`: bearer key of the key server.
* `HOODI_GETH_ADDR`: Hoodi RPC URL. The provisioning workflow also patches its
  payment config with it, because `erc20_processor` v0.5.1 does not support the
  Hoodi environment override. Logs are uploaded only after
  `advanced/redact_rpc_archive.py` has removed it from them.

While `registry.golem.network` is down, the VM workflows set
`GOLEM_REGISTRY_URL=https://polygongas.org/registry`, a stand-in serving
`golem/alpine:latest` (from `examples/transfertest/image/Dockerfile`) and
`golem/node:latest`; remove that `env` line to use the official registry again.

## Running locally

Needs Python 3, Node.js, `/dev/kvm` access (VM runtime) and internet access.

The transfer test, as `test_transfer.yml` runs it (no funds needed):

```bash
./download_binaries.sh
export PATH="$PWD/golem/downloaded:$PATH"
export EXE_UNIT_PATH="$PWD/golem/downloaded/plugins/ya-*.json"
export YAGNA_SUBNET="test-$(openssl rand -hex 4)"
python3 advanced/prepare_runtime.py --num-providers 1   # golem/requestor, golem/provider_0

printf '%s\n' YAGNA_AUTOCONF_APPKEY=66iiOdkvV29 YAGNA_APPKEY=66iiOdkvV29 \
    YA_PAYMENT_NETWORK=hoodi YAGNA_DEV_SKIP_ALLOCATION_VALIDATION=1 \
    GSB_URL=tcp://127.0.0.1:7464 >>golem/requestor/.env
(cd golem/requestor && yagna service run >yagna.log 2>&1 &)

cd golem/provider_0
golemsp setup --no-interactive
ya-provider preset update --no-interactive --name=vm --price="cpu=0.016" --price="duration=1.111"
yagna service run >yagna.log 2>&1 &
../../advanced/wait_for_yagna.sh
ya-provider run >provider.log 2>&1 &
cd ../..

cd examples/transfertest
npm install
YAGNA_APPKEY=66iiOdkvV29 GSB_URL=tcp://127.0.0.1:7464 npm test
cd ../..

kill "$(cat golem/provider_0/providerdir/ya-provider.pid)"
(cd golem/provider_0 && ../../advanced/stop_yagna.sh)
(cd golem/requestor && ../../advanced/stop_yagna.sh)
```

The other workflows follow the same pattern. Each node reads the `.env` of the
directory it runs in. `advanced/wait_for_yagna.sh` waits there until the
daemon's API answers; `advanced/stop_yagna.sh` stops the daemon and waits for
it to exit, so it withdraws its record from the directory.
`examples/clock-skew-event-loss/run_test.sh` and
`examples/relay-identity-switch/run_test.sh` start their own nodes; see the
README next to each. `./cleanup.sh` removes `golem/`.

For Hoodi payments set `HOODI_GETH_ADDR` in the environment or in the ignored
root `.env`; `advanced/prepare_runtime.py` copies it into the generated node
environments. For the multi-allocation example export it or put it in that
example's `.env`.

The other examples (`deposit-js`, `deposit-ts`, `jsexecutor`,
`multi-allocation-double-activity/index-CoreAPI.mjs`,
`debitnotetest/index-double-activity.js`) are not run by any workflow.

## ExeUnit endpoint measurement

`exeunit_endpoint_measure.yml` (manual dispatch only) builds `yagna`,
`ya-provider` and `exe-unit` from `scx1332/yagna-dev` (input `yagna_ref`,
default `golem-p2p`; input `build`, `release-fast` by default or `dev-fast`)
and runs `examples/exeunit-endpoint/measure.py`: the requestor's calls to an
ExeUnit on the old path against the direct path (`YA_EXEUNIT_ENDPOINT`), on
one runner with a local relay and directory. Presets `smoke` (a few minutes),
`measure` (7 rounds per configuration) and `stream` (15 rounds per
configuration of the streamed output alone). It uses no secrets, no test
accounts and not the dev testnet; see `examples/exeunit-endpoint/README.md`.
