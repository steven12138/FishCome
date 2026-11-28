const { chromium } = require('playwright');

async function main() {
    const server = await chromium.launchServer({
        headless: true,
        host: '0.0.0.0',
        port: 7777,
        wsPath: '/twin',
    });
    console.log('Twin Chromium ready:', server.wsEndpoint());
    for (const signal of ['SIGINT', 'SIGTERM']) {
        process.once(signal, () => void server.close());
    }
}

main().catch((error) => {
    console.error(error);
    process.exitCode = 1;
});
