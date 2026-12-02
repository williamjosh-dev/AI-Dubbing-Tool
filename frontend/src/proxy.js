import { createServerClient } from '@supabase/ssr';
import { NextResponse } from 'next/server';

function copyAuthResponseState(source, target) {
  source.cookies.getAll().forEach(({ name, value, ...options }) => {
    target.cookies.set(name, value, options);
  });
  for (const header of ['cache-control', 'expires', 'pragma']) {
    const value = source.headers.get(header);
    if (value) target.headers.set(header, value);
  }
  return target;
}

export async function proxy(request) {
  const url = process.env.NEXT_PUBLIC_SUPABASE_URL;
  const key = process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY
    || process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

  if (!url || !key) {
    return NextResponse.json(
      { error: 'Supabase URL and publishable key are not configured.' },
      { status: 503 },
    );
  }

  let response = NextResponse.next({ request });
  const supabase = createServerClient(url, key, {
    cookies: {
      getAll() {
        return request.cookies.getAll();
      },
      setAll(cookiesToSet, headers) {
        cookiesToSet.forEach(({ name, value }) => {
          request.cookies.set(name, value);
        });
        response = NextResponse.next({ request });
        cookiesToSet.forEach(({ name, value, options }) => {
          response.cookies.set(name, value, options);
        });
        Object.entries(headers).forEach(([name, value]) => {
          response.headers.set(name, value);
        });
      },
    },
  });

  const { data, error } = await supabase.auth.getClaims();
  const claims = data?.claims;
  if (error && error.status >= 500) {
    console.error('Supabase session validation failed:', error.message);
    return NextResponse.json({ error: 'Authentication service is unavailable.' }, { status: 503 });
  }

  const isUploadTokenRoute = request.nextUrl.pathname === '/api/upload-token';
  const isProtectedRoute = isUploadTokenRoute || ['/dashboard', '/dubbing', '/history', '/feedback']
    .some((path) => request.nextUrl.pathname === path || request.nextUrl.pathname.startsWith(`${path}/`));
  const isAuthRoute = ['/sign-in', '/sign-up'].includes(request.nextUrl.pathname);

  if (!claims && isProtectedRoute) {
    if (isUploadTokenRoute) {
      return copyAuthResponseState(
        response,
        NextResponse.json({ detail: 'You must be signed in to upload files.' }, { status: 401 }),
      );
    }

    const signInUrl = request.nextUrl.clone();
    signInUrl.pathname = '/sign-in';
    signInUrl.searchParams.set('next', request.nextUrl.pathname);
    return copyAuthResponseState(response, NextResponse.redirect(signInUrl));
  }

  if (claims && isAuthRoute) {
    const dashboardUrl = request.nextUrl.clone();
    dashboardUrl.pathname = '/dashboard';
    dashboardUrl.search = '';
    return NextResponse.redirect(dashboardUrl);
  }

  return response;
}

export const config = {
  matcher: [
    '/dashboard/:path*',
    '/dubbing/:path*',
    '/history/:path*',
    '/feedback/:path*',
    '/api/upload-token',
    '/sign-in',
    '/sign-up',
  ],
};