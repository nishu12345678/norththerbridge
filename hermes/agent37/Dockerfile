# Northstar desk on Agent37: Agent37's own Hermes image + the pilot + the northstar-desk plugin.
# Built on Agent37's servers by deploy.py (npx agent37 templates build). deploy.py assembles the
# build folder: this Dockerfile, app/ (the pilot, no secrets) and plugin/ (the plugin as a package).
#
# Starting from the stock image (not hermes-base) keeps Agent37's managed model wiring at boot.
# Code goes in /opt and /usr/local, never /home/node, which is replaced by the persistent disk.
FROM ghcr.io/agent37-platform/hermes:2026.11.19a

USER root
COPY app/ /opt/northstar/
COPY plugin/ /usr/local/lib/hermes/plugins/northstar-desk/

# The pilot's packages go into Hermes's own Python, held to the versions Hermes already uses, so
# installing the pilot can never change a package Hermes depends on. If they cannot agree, the
# build fails here, visibly, instead of breaking Hermes at runtime.
RUN uv pip freeze --python /opt/hermes/.venv/bin/python | grep -vE '^-e |@ file:' > /tmp/hermes-pins.txt \
  && uv pip install --python /opt/hermes/.venv/bin/python -c /tmp/hermes-pins.txt \
       "rdflib>=7.0" "pyshacl>=0.26" "owlrl>=6.0" "rank-bm25>=0.2.2" "fastapi>=0.110" "httpx>=0.27" \
       "pydantic>=2.6" "python-dotenv>=1.0" "pyyaml>=6.0" "anthropic>=0.40" "syntropylabs-evalkit>=0.3.9" \
  && uv pip install --python /opt/hermes/.venv/bin/python /usr/local/lib/hermes/plugins/northstar-desk \
  && /opt/hermes/.venv/bin/python - <<'PY'
import importlib.metadata as m
eps = m.entry_points()
names = {e.name for e in (eps.select(group="hermes_agent.plugins") if hasattr(eps, "select") else eps.get("hermes_agent.plugins", []))}
assert "northstar-desk" in names, names
PY
RUN cd /opt/northstar && NORTHSTAR_OFFLINE=1 EVALKIT_DISABLED=true NORTHSTAR_RUNS=/tmp/ns-runs NORTHSTAR_ERP_DB=/tmp/ns-erp.sqlite \
     /opt/hermes/.venv/bin/python -c "from northstar.ingest import get_ticket; from northstar.pipeline import handle; from northstar.tools.erp_client import in_process_client; d = handle(get_ticket('TKT-2026-1014'), in_process_client(), save=False, escalate=False); assert d.previews, d.outcome; print('pilot self-test:', d.outcome)" \
  && rm -rf /tmp/ns-runs /tmp/ns-erp.sqlite \
  && chown -R 1000:1000 /opt/northstar

# Where the pilot keeps its state: on the instance's persistent disk.
ENV NORTHSTAR_REPO=/opt/northstar \
    NORTHSTAR_RUNS=/home/node/northstar/runs \
    NORTHSTAR_ERP_DB=/home/node/northstar/erp.sqlite \
    NORTHSTAR_IDENTITIES=/home/node/northstar/staff_identities.yaml

USER node
