#!/bin/bash
# Start / stop the oCUDU network the energy harness drives (RAN_BACKEND=ocudu, docs/OCUDU_INTEGRATION.md).
#   ocudu_rsg/run/run.sh up | down | status | logs
# Same pattern as ~/MWC27/ochestrator/scripts/tmexp/run.sh: host-built binaries in the ocudu/gnb image, CU-CP and DU
# in one network namespace (es_cu's). Remote control published on the host:
#   DU    127.0.0.1:18101  (OCUDU_DU_WS=ws://127.0.0.1:18101)
#   CU-CP 127.0.0.1:18102  (OCUDU_CUCP_WS=ws://127.0.0.1:18102)
# Uses the MWC27 DU zone (cores 3-35): never at the same time as MWC27 real mode or tmexp.
set -euo pipefail
D="$(cd "$(dirname "$0")" && pwd)"
OCUDU=${OCUDU:-$HOME/ocudu202612/ocudu_es/build/apps}   # ea1f0fe + MWC27 test-mode traffic / cell limits
IMG=${IMG:-ocudu/gnb}
CU_CPUS=${CU_CPUS:-65-66}
DU_CPUS=${DU_CPUS:-3,4-35}
DU_CFG=${DU_CFG:-du_12c.yml}

up() {
  down >/dev/null
  mkdir -p "$D/logs" "$D/bin"
  cp "$OCUDU/du/odu" "$OCUDU/cu_cp/ocucp" "$D/bin/"
  for l in libyaml-cpp.so.0.7 libzmq.so.5 libnorm.so.1 libpgm-5.3.so.0 libsodium.so.23; do
    cp -L "/lib/aarch64-linux-gnu/$l" "$D/bin/"
  done
  docker run -d --name es_cu --privileged --cpuset-cpus "$CU_CPUS" \
    -p 127.0.0.1:18101:8001 -p 127.0.0.1:18102:8002 \
    -e LD_LIBRARY_PATH=/cfg/bin -v "$D:/cfg:ro" -v "$D/logs:/logs" "$IMG" /cfg/bin/ocucp -c /cfg/cu_cp.yml >/dev/null
  sleep 2
  docker run -d --name es_du --privileged --network container:es_cu --cpuset-cpus "$DU_CPUS" \
    -e LD_LIBRARY_PATH=/cfg/bin -v "$D:/cfg:ro" -v "$D/logs:/logs" "$IMG" /cfg/bin/odu -c "/cfg/$DU_CFG" >/dev/null
  sleep 6
  status
}

down() { docker rm -f es_du es_cu 2>/dev/null | tr '\n' ' '; echo; }

status() {
  for n in es_cu es_du; do
    printf '%-6s %-10s %s\n' "$n" "$(docker inspect -f '{{.State.Status}}' $n 2>/dev/null || echo missing)" \
      "$(docker inspect -f '{{.HostConfig.CpusetCpus}}' $n 2>/dev/null)"
  done
}

logs() { for n in es_cu es_du; do echo "== $n"; docker logs --tail "${2:-30}" $n 2>&1; done; }

"${1:-status}" "$@"
