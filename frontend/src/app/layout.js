import './global.css';
import AppShell from './components/app-shell';

export const metadata = {
  title: 'Voxa — Make every voice global',
  description: 'Create natural-sounding dubs for your audio and video. Translate your story, synthesize a voice, and share it with the world.',
};

export default function RootLayout({ children }) {
  return (
    <html lang="en" suppressHydrationWarning>
      <body className="bg-slate-50 text-slate-900 antialiased" suppressHydrationWarning>
        <AppShell>{children}</AppShell>
      </body>
    </html>
  );
}
