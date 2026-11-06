FROM node:22-slim

# Open beta: pinned, so an update happens only on purpose.
RUN npm install -g --omit=dev obsidian-headless@0.0.14 && npm cache clean --force

# /state holds the «last fully synced» mark for the bot's watch (run.mjs). It is its own
# volume: inside /vault the mark would itself be synced to every device.
RUN mkdir -p /vault /state && chown node:node /vault /state
COPY run.mjs /opt/run.mjs
USER node
WORKDIR /vault
CMD ["node", "/opt/run.mjs"]
