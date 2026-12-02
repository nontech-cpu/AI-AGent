import { Platform } from 'react-native';
import Constants from 'expo-constants';
import {
  AvatarConfig,
  ChatMessage,
  SyncSnapshot,
  UserPreferences,
  UserProfile,
} from '../types/api';

let _runtimeApiBase: string | null = null;
let _authToken: string | null = null;
let _chatId: string | null = null;

export function getDefaultApiBase(): string {
  const envUrl =
    (typeof process !== 'undefined' && process.env && process.env.EXPO_PUBLIC_API_URL) || '';
  if (envUrl.trim()) return envUrl.trim().replace(/\/+$/, '');
  if (Platform.OS === 'web' && typeof window !== 'undefined') {
    const host = window.location.hostname;
    if (host === 'localhost' || host === '127.0.0.1') {
      return 'http://127.0.0.1:8000';
    }
    return window.location.origin;
  }
  // Auto-detect PC LAN host from Expo Go bundler hostUri (e.g., 192.168.1.13:8081 -> http://192.168.1.13:8000)
  const hostUri =
    Constants.expoConfig?.hostUri ||
    (Constants as any).manifest2?.extra?.expoGo?.debuggerHost ||
    (Constants as any).manifest?.debuggerHost ||
    '';
  if (hostUri && typeof hostUri === 'string') {
    const lanHost = hostUri.split(':')[0].trim();
    if (lanHost && lanHost !== 'localhost' && lanHost !== '127.0.0.1') {
      return `http://${lanHost}:8000`;
    }
  }
  if (Platform.OS === 'android') return 'http://10.0.2.2:8000';
  return 'http://127.0.0.1:8000';
}

export function setApiContext(opts: { apiBase?: string | null; token?: string | null; chatId?: string | number | null }) {
  if (opts.apiBase !== undefined) {
    _runtimeApiBase = opts.apiBase ? opts.apiBase.trim().replace(/\/+$/, '') : null;
  }
  if (opts.token !== undefined) {
    _authToken = opts.token || null;
  }
  if (opts.chatId !== undefined) {
    _chatId = opts.chatId != null ? String(opts.chatId) : null;
  }
}

export function getActiveApiBase(): string {
  return _runtimeApiBase || getDefaultApiBase();
}

export async function apiRequest<T = any>(
  path: string,
  opts: {
    method?: 'GET' | 'POST' | 'PATCH' | 'DELETE';
    body?: any;
    timeoutMs?: number;
    skipChatParam?: boolean;
  } = {}
): Promise<T> {
  const base = getActiveApiBase();
  const method = opts.method || 'GET';
  const timeoutMs = opts.timeoutMs || (path.includes('/chat/') ? 65000 : 20000);
  const headers: Record<string, string> = {
    Accept: 'application/json',
  };
  if (_authToken) headers['Authorization'] = `Bearer ${_authToken}`;
  if (_chatId) headers['X-Chat-Id'] = _chatId;

  let bodyStr: string | undefined;
  if (opts.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    bodyStr = JSON.stringify(opts.body);
  }

  const sep = path.includes('?') ? '&' : '?';
  const appendChat = !opts.skipChatParam && _chatId && path.startsWith('/api/');
  const url = `${base}${path}${appendChat ? `${sep}chat_id=${encodeURIComponent(_chatId!)}` : ''}`;

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  let res: Response;
  try {
    res = await fetch(url, {
      method,
      headers,
      body: bodyStr,
      signal: controller.signal,
    });
  } catch (err: any) {
    clearTimeout(timer);
    if (err?.name === 'AbortError') {
      throw new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`);
    }
    throw new Error(`Cannot reach SapticAI backend (${base}). Check server/URL.`);
  } finally {
    clearTimeout(timer);
  }

  const raw = await res.text();
  let parsed: any = {};
  try {
    parsed = raw ? JSON.parse(raw) : {};
  } catch {
    parsed = { raw };
  }
  if (!res.ok) {
    throw new Error(parsed?.detail || parsed?.message || `HTTP ${res.status}`);
  }
  return parsed as T;
}

export const sapticApi = {
  health: () => apiRequest<{ status: string }>('/health', { skipChatParam: true, timeoutMs: 8000 }),

  startTelegramVerification: (phone: string, deviceId?: string) =>
    apiRequest<{
      verification_id: string;
      telegram_url: string;
      expires_in_seconds: number;
    }>('/web/verification/start', {
      method: 'POST',
      body: { phone, device_id: deviceId },
      skipChatParam: true,
    }),

  verifyTelegramOtp: (verificationId: string, otp: string, deviceId?: string) =>
    apiRequest<{
      verified: boolean;
      chat_id?: number;
      app_token?: string;
      security_code?: string;
    }>('/web/verification/verify', {
      method: 'POST',
      body: { verification_id: verificationId, otp, device_id: deviceId },
      skipChatParam: true,
    }),

  createSession: (payload: { chat_id?: number; verification_id?: string }) =>
    apiRequest<{
      token: string;
      chat_id: number;
      public_uid?: string;
      username?: string;
      persona?: string;
      security_code?: string;
      avatar_config?: AvatarConfig;
    }>('/api/v1/auth/session', { method: 'POST', body: payload, skipChatParam: true }),

  syncPulse: () => apiRequest<{ sync_version: number }>('/api/v1/sync/pulse'),

  syncSnapshot: () => apiRequest<SyncSnapshot>('/api/v1/sync/snapshot'),

  forceSyncAll: () =>
    apiRequest<{ status: string; snapshot: SyncSnapshot }>('/api/v1/sync/all', { method: 'POST' }),

  sendChatMessage: (message: string, history: ChatMessage[]) =>
    apiRequest<{
      reply: string;
      action_taken: boolean;
      tool_calls?: string[];
      animation_hint?: string;
      pending_action?: any;
      wipe_executed?: boolean;
      sync_version?: number;
    }>('/api/v1/chat/message', {
      method: 'POST',
      body: {
        message,
        history: history.slice(-8).map((m) => ({
          role: m.role === 'ai' ? 'assistant' : 'user',
          content: m.text,
        })),
      },
    }),

  createTask: (title: string, status: string, priority: string) =>
    apiRequest('/api/v1/tasks', { method: 'POST', body: { title, status, priority } }),

  moveTask: (cardId: number, status: string) =>
    apiRequest(`/api/v1/boards/cards/${cardId}/move`, { method: 'PATCH', body: { status } }),

  deleteTask: (cardId: number) =>
    apiRequest(`/api/v1/boards/cards/${cardId}`, { method: 'DELETE' }),

  generateAiTasks: () => apiRequest<{ generated_count?: number }>('/api/v1/tasks/generate-ai', { method: 'POST' }),

  createReminder: (payload: { title: string; due_date: string; due_time?: string; category?: string }) =>
    apiRequest('/api/v1/reminders', { method: 'POST', body: payload }),

  updateReminder: (id: number, completed: boolean) =>
    apiRequest(`/api/v1/reminders/${id}`, { method: 'PATCH', body: { completed } }),

  deleteReminder: (id: number) =>
    apiRequest(`/api/v1/reminders/${id}`, { method: 'DELETE' }),

  createCalendarEvent: (payload: { title: string; start_iso: string; duration_minutes: number }) =>
    apiRequest('/api/v1/calendar/events', { method: 'POST', body: payload }),

  createList: (name: string, category: string, items: string[]) =>
    apiRequest('/api/v1/lists', { method: 'POST', body: { name, category, items } }),

  addListItem: (listId: number, title: string) =>
    apiRequest(`/api/v1/lists/${listId}/items`, { method: 'POST', body: { title } }),

  toggleListItem: (itemId: number, checked?: boolean) =>
    apiRequest(`/api/v1/lists/items/${itemId}/toggle`, { method: 'PATCH', body: { checked } }),

  saveCloudyMemory: (title: string, content: string, bubbleSlug: string) =>
    apiRequest('/api/v1/cloudy/memories', {
      method: 'POST',
      body: { title, content, bubble_slug: bubbleSlug },
    }),

  deleteCloudyMemory: (memoryId: number) =>
    apiRequest(`/api/v1/cloudy/memories/${memoryId}`, { method: 'DELETE' }),

  checkUsername: (username: string) =>
    apiRequest<{ available: boolean; message: string }>(
      `/api/v1/user/check-username?username=${encodeURIComponent(username)}`
    ),

  claimUsername: (username: string) =>
    apiRequest<{ status: string; username: string; message: string }>('/api/v1/user/claim-username', {
      method: 'POST',
      body: { username },
    }),

  updateAvatar: (cfg: AvatarConfig) =>
    apiRequest<{ status: string; avatar_config: AvatarConfig }>('/api/v1/user/avatar', {
      method: 'POST',
      body: cfg,
    }),

  updatePreferences: (prefs: Partial<UserPreferences>) =>
    apiRequest<{ status: string }>('/api/v1/user/preferences', {
      method: 'POST',
      body: prefs,
    }),

  submitFeedback: (payload: { category: string; rating: number; message: string; platform?: string }) =>
    apiRequest<{ id: number; status: string }>('/api/v1/feedback', {
      method: 'POST',
      body: { ...payload, platform: Platform.OS },
    }),

  getGoogleConnectUrl: (returnUrl: string) =>
    apiRequest<{ auth_url?: string }>(
      `/api/v1/tools/google/connect-url?return_url=${encodeURIComponent(returnUrl)}`
    ),

  disconnectGoogle: () => apiRequest('/api/v1/tools/google/disconnect', { method: 'POST' }),

  securityChallenge: () =>
    apiRequest<{ challenge_id: string; delivered_via: string; dev_pass_code?: string }>(
      '/api/v1/security/challenge',
      { method: 'POST' }
    ),

  securityUnlock: (challengeId: string, passCode: string) =>
    apiRequest<{ security_code: string; api_token_preview: string; full_token: string }>(
      '/api/v1/security/unlock',
      { method: 'POST', body: { challenge_id: challengeId, pass_code: passCode } }
    ),

  securityRotateCode: () =>
    apiRequest<{ security_code: string }>('/api/v1/security/rotate-code', { method: 'POST' }),

  wipeVerifyCode: (code: string) =>
    apiRequest<{ confirm_token: string }>('/api/v1/security/wipe/verify-code', {
      method: 'POST',
      body: { code },
    }),

  wipeConfirm: (confirmToken: string) =>
    apiRequest<{ wipe_executed: boolean }>('/api/v1/security/wipe/confirm', {
      method: 'POST',
      body: { confirm_token: confirmToken, confirm: true },
    }),
};
