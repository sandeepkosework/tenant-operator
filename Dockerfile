# The Bridge meta-builder (meta-builder/, a Node.js script) ships in this same image: the seed Job
# the operator creates for each tenant runs THIS image with `node /opt/meta-builder/tenantBridgeMeta.js`,
# so the operator and the seed always carry the same version (one image, one tag).
# Dependencies are installed in a Node stage (bcrypt compiles a native module) and copied over.
FROM node:20-slim AS meta-builder
WORKDIR /opt/meta-builder
COPY meta-builder/package.json meta-builder/package-lock.json* ./
RUN npm install --omit=dev
COPY meta-builder/tenantBridgeMeta.js meta-builder/bridge-schema-definition.js meta-builder/actor.template.js meta-builder/metaBridgeInfo_template.json ./
COPY meta-builder/QRaie-Table-Script.sql meta-builder/QRaie-Database-Default-Inserts.sql ./

FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    git openssh-client \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Node runtime + the meta-builder with its node_modules (same Debian release as the Node stage).
COPY --from=meta-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=meta-builder /opt/meta-builder /opt/meta-builder

COPY app ./app
COPY templates ./templates
COPY clusters.yaml .

# Non-root user for the container image. Named "tenantop", not "operator" --
# python:3.12-slim's base image already ships a system group called
# "operator" (GID 37, for telephony tooling), which collides with useradd's
# default of creating a same-named primary group.
RUN useradd -u 1000 -m tenantop && chown -R tenantop:tenantop /app
USER tenantop

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
