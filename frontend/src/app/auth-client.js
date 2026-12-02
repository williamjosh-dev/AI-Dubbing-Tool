'use client';

import { createBrowserClient } from '@supabase/ssr';

let supabase;

export function getAuthClient() {
  if (supabase) return supabase;

  const url = process.env.NEXT_PUBLIC_SUPABASE_URL;
  const key = process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY
    || process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

  if (!url || !key) {
    throw new Error('Supabase URL and publishable key are not configured.');
  }

  supabase = createBrowserClient(url, key);
  return supabase;
}

export async function authFetch(input, init = {}) {
  const { data, error } = await getAuthClient().auth.getSession();
  if (error) throw error;
  if (!data.session?.access_token) {
    throw new Error('You must be signed in to perform this action.');
  }

  const headers = new Headers(init.headers);
  headers.set('Authorization', `Bearer ${data.session.access_token}`);
  return fetch(input, { ...init, headers });
}
