import { Platform } from 'react-native';
import * as SecureStore from 'expo-secure-store';

const MEMORY_FALLBACK = new Map<string, string>();

export async function getSecureItem(key: string): Promise<string | null> {
  if (Platform.OS === 'web') {
    try {
      return typeof localStorage !== 'undefined' ? localStorage.getItem(key) : null;
    } catch {
      return MEMORY_FALLBACK.get(key) ?? null;
    }
  }
  try {
    return await SecureStore.getItemAsync(key);
  } catch {
    return MEMORY_FALLBACK.get(key) ?? null;
  }
}

export async function setSecureItem(key: string, value: string): Promise<void> {
  MEMORY_FALLBACK.set(key, value);
  if (Platform.OS === 'web') {
    try {
      if (typeof localStorage !== 'undefined') localStorage.setItem(key, value);
    } catch {}
    return;
  }
  try {
    await SecureStore.setItemAsync(key, value);
  } catch {}
}

export async function deleteSecureItem(key: string): Promise<void> {
  MEMORY_FALLBACK.delete(key);
  if (Platform.OS === 'web') {
    try {
      if (typeof localStorage !== 'undefined') localStorage.removeItem(key);
    } catch {}
    return;
  }
  try {
    await SecureStore.deleteItemAsync(key);
  } catch {}
}

export const STORAGE_KEYS = {
  TOKEN: 'saptic_app_token',
  CHAT_ID: 'saptic_chat_id',
  SECURITY_CODE: 'saptic_security_code',
  API_BASE: 'saptic_api_base_url',
  THEME: 'saptic_ui_theme',
  PUBLIC_UID: 'saptic_public_uid',
  USERNAME: 'saptic_username',
  DEVICE_ID: 'saptic_device_id',
} as const;

export async function getOrCreateDeviceId(): Promise<string> {
  const existing = await getSecureItem(STORAGE_KEYS.DEVICE_ID);
  if (existing) return existing;
  const created = `mob_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
  await setSecureItem(STORAGE_KEYS.DEVICE_ID, created);
  return created;
}
