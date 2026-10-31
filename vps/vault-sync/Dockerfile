FROM node:22-slim

# Open beta: pinned, so an update happens only on purpose.
RUN npm install -g --omit=dev obsidian-headless@0.0.14 && npm cache clean --force

RUN mkdir -p /vault && chown node:node /vault
USER node
WORKDIR /vault
CMD ["ob", "sync", "--continuous", "--path", "/vault"]
