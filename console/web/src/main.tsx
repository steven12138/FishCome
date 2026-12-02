import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { Toaster } from 'sonner';
import App from './App';
import './index.css';

const dark = document.documentElement.classList.contains('dark');

createRoot(document.getElementById('root')!).render(
	<StrictMode>
		<App />
		<Toaster theme={dark ? 'dark' : 'light'} richColors position="top-right" closeButton />
	</StrictMode>
);
