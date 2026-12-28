import axios, {
  type AxiosError,
  type AxiosInstance,
  type InternalAxiosRequestConfig,
} from 'axios';

import { stripTrailingSlashes } from '@/utils/text';

const AUTH_HEADER = 'Authorization';
const LOCALE_HEADER = 'Accept-Language';

let configured = false;
let originalFetch: typeof window.fetch | null = null;

export const httpClient = axios;
export const apiV1Client = axios.create({ baseURL: '/api/v1' });

function getToken(): string | null {
  return localStorage.getItem('token');
}

function getLocale(): string | null {
  return localStorage.getItem('astrbot-locale');
}

function setAxiosHeader(
  headers: InternalAxiosRequestConfig['headers'],
  key: string,
  value: string,
) {
  if (typeof headers.set === 'function') {
    headers.set(key, value);
    return;
  }
  headers[key] = value;
}

function hasAxiosHeader(
  headers: InternalAxiosRequestConfig['headers'],
  key: string,
) {
  return typeof headers.has === 'function'
    ? headers.has(key)
    : Boolean(headers[key]);
}

function attachAxiosHeaders(config: InternalAxiosRequestConfig) {
  let rawUrl: string;
  try {
    rawUrl = axios.getUri(config);
  } catch {
    if (!config.url && !config.baseURL) {
      rawUrl = window.location.href;
    } else {
      return config;
    }
  }
  try {
    const requestUrl = new URL(rawUrl, window.location.href);
    if (requestUrl.origin !== window.location.origin) {
      return config;
    }
  } catch {
    return config;
  }

  const token = getToken();
  if (token && !hasAxiosHeader(config.headers, AUTH_HEADER)) {
    setAxiosHeader(config.headers, AUTH_HEADER, `Bearer ${token}`);
  }

  const locale = getLocale();
  if (locale && !hasAxiosHeader(config.headers, LOCALE_HEADER)) {
    setAxiosHeader(config.headers, LOCALE_HEADER, locale);
  }

  return config;
}

const AUTH_CHALLENGE_PATHS = [
  '/api/v1/auth/login',
  '/api/v1/auth/setup',
  '/api/v1/auth/setup-status',
];

function resolveRequestPath(error: AxiosError): string {
  try {
    const url = error.config?.url || '';
    const baseURL = error.config?.baseURL;
    const resolvedUrl =
      url && baseURL && !/^([a-z][a-z\d+\-.]*:)?\/\//i.test(url)
        ? `${stripTrailingSlashes(baseURL)}/${url.replace(/^\/+/, '')}`
        : url;
    const requestUrl = new URL(resolvedUrl || '/', window.location.origin);
    return requestUrl.origin === window.location.origin
      ? requestUrl.pathname
      : '';
  } catch {
    return '';
  }
}

function isAuthChallenge(error: AxiosError, requestPath: string): boolean {
  const totpRequired = (
    error.response?.data as { data?: { totp_required?: boolean } } | undefined
  )?.data?.totp_required;
  return AUTH_CHALLENGE_PATHS.includes(requestPath) || Boolean(totpRequired);
}

function clearSessionOnUnauthorized() {
  ['user', 'token', 'change_pwd_hint', 'password_upgrade_required'].forEach(
    (key) => {
      localStorage.removeItem(key);
    },
  );
  if (!window.location.hash.startsWith('#/auth/login')) {
    window.location.hash = '/auth/login';
  }
}

function normalizeAxiosError(error: AxiosError) {
  if (error.response?.status === 401) {
    const requestPath = resolveRequestPath(error);
    if (
      requestPath.startsWith('/api/') &&
      !isAuthChallenge(error, requestPath)
    ) {
      clearSessionOnUnauthorized();
    }
  }

  if (error.response?.status === 429) {
    const data = error.response.data as { message?: string } | undefined;
    if (data?.message) {
      error.message = data.message;
    }
  }
  throw error;
}

function installAxiosInterceptors(instance: AxiosInstance) {
  instance.interceptors.request.use(attachAxiosHeaders);
  instance.interceptors.response.use(
    (response) => response,
    normalizeAxiosError,
  );
}

export function fetchWithAuth(input: RequestInfo | URL, init?: RequestInit) {
  const fetchImpl = originalFetch ?? window.fetch.bind(window);
  const credentials =
    init?.credentials ??
    (input instanceof Request ? input.credentials : undefined);
  if (credentials === 'omit') return fetchImpl(input, init);

  try {
    const requestUrl = new URL(
      input instanceof Request ? input.url : input,
      window.location.href,
    );
    if (requestUrl.origin !== window.location.origin) {
      return fetchImpl(input, init);
    }
  } catch {
    return fetchImpl(input, init);
  }
  const token = getToken();
  const locale = getLocale();

  if (!token && !locale) {
    return fetchImpl(input, init);
  }

  const requestHeaders =
    typeof input !== 'string' && 'headers' in input ? input.headers : undefined;
  const headers = new Headers(init?.headers || requestHeaders);

  if (token && !headers.has(AUTH_HEADER)) {
    headers.set(AUTH_HEADER, `Bearer ${token}`);
  }
  if (locale && !headers.has(LOCALE_HEADER)) {
    headers.set(LOCALE_HEADER, locale);
  }

  return fetchImpl(input, { ...init, headers });
}

export function setupHttpClient() {
  if (configured) {
    return;
  }

  installAxiosInterceptors(axios);
  installAxiosInterceptors(apiV1Client);

  originalFetch = window.fetch.bind(window);
  window.fetch = fetchWithAuth;

  configured = true;
}
