import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

// `npm run dev` proxies the bridge like the Go server does in production.
const bridge = process.env.TWIN_BRIDGE ?? 'http://127.0.0.1:8768';

export default defineConfig({
	plugins: [react(), tailwindcss()],
	build: { outDir: '../dist', emptyOutDir: true, chunkSizeWarningLimit: 1500 },
	server: {
		port: 5173,
		proxy: {
			'/api': { target: bridge, changeOrigin: true },
			'/config': { target: bridge, changeOrigin: true }
		}
	}
});
