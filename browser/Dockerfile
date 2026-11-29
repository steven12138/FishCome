FROM mcr.microsoft.com/playwright:v1.61.0-noble
ARG PLAYWRIGHT_VERSION=1.65.1
WORKDIR /opt/twin-browser
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/twin-browser/browsers
RUN npm install --no-audit --no-fund --save-exact playwright@${PLAYWRIGHT_VERSION} \
    && npx playwright install --only-shell chromium
COPY server.cjs .
USER pwuser
ENV HOME=/home/pwuser
EXPOSE 7777
CMD ["node", "server.cjs"]
