import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Platform,
  Pressable,
  StyleSheet,
  Text,
  View,
} from 'react-native';
import { LinearGradient } from 'expo-linear-gradient';
import { BlurView } from 'expo-blur';
import { SafeAreaProvider, SafeAreaView } from 'react-native-safe-area-context';
import { Ionicons } from '@expo/vector-icons';
import { StatusBar } from 'expo-status-bar';
import * as Haptics from 'expo-haptics';

import { getThemeTokens } from './src/theme/tokens';
import {
  AvatarActionMode,
  AvatarConfig,
  ChatMessage,
  SyncSnapshot,
  ThemeKey,
} from './src/types/api';
import {
  deleteSecureItem,
  getSecureItem,
  setSecureItem,
  STORAGE_KEYS,
} from './src/services/storage';
import { sapticApi, setApiContext } from './src/services/api';
import { SapticAvatar3D, SapticAvatarLoader } from './src/components/SapticAvatar3D';
import { LoginScreen } from './src/screens/LoginScreen';
import { DashboardScreen } from './src/screens/DashboardScreen';
import { TasksScreen } from './src/screens/TasksScreen';
import { ChatScreen } from './src/screens/ChatScreen';
import { CalendarScreen } from './src/screens/CalendarScreen';
import { CloudyListsScreen } from './src/screens/CloudyListsScreen';
import { SettingsAndAvatarScreen } from './src/screens/SettingsAndAvatarScreen';

type AppTab = 'dashboard' | 'tasks' | 'chat' | 'calendar' | 'cloudy' | 'settings';

function mergeSyncedChatMessages(serverMsgs: ChatMessage[], localMsgs: ChatMessage[]): ChatMessage[] {
  const base = Array.isArray(serverMsgs) ? [...serverMsgs] : [];
  const pending = (localMsgs || []).filter((m) => m && (m._optimistic || m.pendingTyping));
  if (!pending.length) return base;
  const norm = (m: ChatMessage) => `${m.role}::${String(m.text || '').trim()}`;
  const tailKeys = new Set(base.slice(-Math.max(8, pending.length * 2)).map(norm));
  for (const m of pending) {
    if (m.pendingTyping || !tailKeys.has(norm(m))) {
      base.push(m);
    }
  }
  return base;
}

export default function App() {
  const [booting, setBooting] = useState(true);
  const [auth, setAuth] = useState<{ token: string; chatId: number } | null>(null);
  const [activeTab, setActiveTab] = useState<AppTab>('dashboard');
  const [themeKey, setThemeKey] = useState<ThemeKey>('azure');
  const [largerText, setLargerText] = useState(false);
  const [snapshot, setSnapshot] = useState<SyncSnapshot | null>(null);
  const [avatarConfig, setAvatarConfig] = useState<AvatarConfig>({ preset_skin: 'saptic_classic' });
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [syncing, setSyncing] = useState(false);
  const [chatInFlight, setChatInFlight] = useState(false);
  const [avatarMode, setAvatarMode] = useState<AvatarActionMode>('idle');
  const [toast, setToast] = useState<string | null>(null);
  const chatSeqRef = useRef(0);

  const theme = getThemeTokens(themeKey, largerText);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast((cur) => (cur === msg ? null : cur)), 2600);
  }, []);

  const refreshSnapshot = useCallback(async () => {
    if (!auth) return;
    setSyncing(true);
    const seqAtStart = chatSeqRef.current;
    try {
      const snap = await sapticApi.syncSnapshot();
      setSnapshot(snap);
      if (snap.user_profile?.avatar_config) {
        setAvatarConfig(snap.user_profile.avatar_config);
      }
      if (snap.preferences?.theme) {
        setThemeKey(snap.preferences.theme);
      }
      if (snap.preferences?.larger_text !== undefined) {
        setLargerText(Boolean(snap.preferences.larger_text));
      }
      if (!chatInFlight && seqAtStart === chatSeqRef.current) {
        const srvMsgs: ChatMessage[] = (snap.chat_history || []).map((m, idx) => ({
          id: `srv_${idx}`,
          role: m.role === 'user' ? 'user' : 'ai',
          text: m.text || m.message || '',
        }));
        setMessages((prev) => mergeSyncedChatMessages(srvMsgs, prev));
      }
    } catch (e: any) {
      console.warn('Snapshot refresh failed:', e?.message);
    } finally {
      setSyncing(false);
    }
  }, [auth, chatInFlight]);

  // Initial boot restore from SecureStore + optional URL query (?chat_id=...) for instant preview
  useEffect(() => {
    (async () => {
      try {
        const storedApi = await getSecureItem(STORAGE_KEYS.API_BASE);
        const storedTheme = (await getSecureItem(STORAGE_KEYS.THEME)) as ThemeKey | null;
        if (storedTheme) setThemeKey(storedTheme);
        if (storedApi) setApiContext({ apiBase: storedApi });

        let tok = await getSecureItem(STORAGE_KEYS.TOKEN);
        let cidStr = await getSecureItem(STORAGE_KEYS.CHAT_ID);

        if (Platform.OS === 'web' && typeof window !== 'undefined') {
          const qp = new URLSearchParams(window.location.search);
          const qCid = qp.get('chat_id');
          if (qCid && !cidStr) {
            const sess = await sapticApi.createSession({ chat_id: parseInt(qCid, 10) });
            tok = sess.token;
            cidStr = String(sess.chat_id);
            await setSecureItem(STORAGE_KEYS.TOKEN, tok);
            await setSecureItem(STORAGE_KEYS.CHAT_ID, cidStr);
          }
        }

        if (tok && cidStr) {
          const cidNum = parseInt(cidStr, 10);
          setApiContext({ token: tok, chatId: cidNum });
          setAuth({ token: tok, chatId: cidNum });
        }
      } catch {}
      setBooting(false);
    })();
  }, []);

  useEffect(() => {
    if (auth) {
      refreshSnapshot();
    }
  }, [auth, refreshSnapshot]);

  // 4.5s background pulse sync
  useEffect(() => {
    if (!auth) return;
    const iv = setInterval(async () => {
      if (chatInFlight || syncing) return;
      try {
        const p = await sapticApi.syncPulse();
        if (snapshot && p.sync_version && Number(p.sync_version) !== Number(snapshot.sync_version)) {
          await refreshSnapshot();
        }
      } catch {}
    }, 4500);
    return () => clearInterval(iv);
  }, [auth, chatInFlight, syncing, snapshot, refreshSnapshot]);

  const handleSendChat = async (text: string) => {
    if (chatInFlight) return;
    chatSeqRef.current += 1;
    const seq = chatSeqRef.current;
    const typingId = `typing_${seq}_${Date.now()}`;
    setChatInFlight(true);
    setMessages((prev) => [
      ...prev,
      { id: `u_${seq}_${Date.now()}`, role: 'user', text, _optimistic: true },
      { id: typingId, role: 'ai', text: 'Thinking & syncing live state...', pendingTyping: true, _optimistic: true },
    ]);

    try {
      const res = await sapticApi.sendChatMessage(text, messages.filter((m) => !m.pendingTyping));
      const hint = (res.animation_hint as AvatarActionMode) || 'idle';
      setAvatarMode(hint);
      setMessages((prev) =>
        prev
          .filter((m) => m.id !== typingId)
          .concat({
            id: `ai_${seq}_${Date.now()}`,
            role: 'ai',
            text: res.reply,
            pendingAction: res.pending_action || null,
            animationHint: hint,
            toolCalls: res.tool_calls || [],
            _optimistic: true,
          })
      );
      if (res.wipe_executed) showToast('All data wiped cleanly');
      setTimeout(() => setAvatarMode('idle'), 3500);
      setChatInFlight(false);
      await refreshSnapshot();
    } catch (e: any) {
      setMessages((prev) =>
        prev
          .filter((m) => m.id !== typingId)
          .concat({
            id: `err_${seq}_${Date.now()}`,
            role: 'ai',
            text: `⚠️ ${e?.message || 'Unable to reach SapticAI backend'}`,
            _optimistic: true,
          })
      );
      setChatInFlight(false);
    }
  };

  const handleLogout = async () => {
    await deleteSecureItem(STORAGE_KEYS.TOKEN);
    await deleteSecureItem(STORAGE_KEYS.CHAT_ID);
    await deleteSecureItem(STORAGE_KEYS.SECURITY_CODE);
    setApiContext({ token: null, chatId: null });
    setAuth(null);
    setSnapshot(null);
    setMessages([]);
    setActiveTab('dashboard');
  };

  const switchTab = (tab: AppTab) => {
    Haptics.selectionAsync().catch(() => {});
    setActiveTab(tab);
  };

  if (booting) {
    return (
      <SafeAreaProvider>
        <LinearGradient colors={theme.bgGradient} style={styles.center}>
          <SapticAvatarLoader config={avatarConfig} size={56} label="Starting SapticAI..." textColor={theme.primary} />
        </LinearGradient>
      </SafeAreaProvider>
    );
  }

  if (!auth) {
    return (
      <SafeAreaProvider>
        <StatusBar style={theme.isDark ? 'light' : 'dark'} />
        <LoginScreen
          theme={theme}
          onAuthenticated={(res) => {
            setAuth({ token: res.token, chatId: res.chatId });
          }}
        />
      </SafeAreaProvider>
    );
  }

  return (
    <SafeAreaProvider>
      <StatusBar style={theme.isDark ? 'light' : 'dark'} />
      <LinearGradient colors={theme.bgGradient} style={styles.flex}>
        <SafeAreaView style={styles.flex} edges={['top']}>
          {/* Top Bar */}
          <View style={styles.topHeader}>
            <Pressable
              onPress={() => switchTab('settings')}
              style={[styles.topPillBtn, { backgroundColor: theme.cardSurface, borderColor: theme.cardBorder }]}
            >
              <Ionicons name="menu" size={18} color={theme.inkPrimary} />
              <Text style={{ color: theme.inkPrimary, fontWeight: '700', fontSize: 13 }}>Menu</Text>
            </Pressable>

            <View style={styles.brandRow}>
              <Text style={{ color: theme.inkPrimary, fontWeight: '800', fontSize: 16 }}>SapticAI</Text>
              {syncing ? <SapticAvatarLoader config={avatarConfig} size={22} /> : null}
            </View>

            <Pressable
              onPress={() => switchTab('settings')}
              style={[styles.topCircleBtn, { backgroundColor: theme.cardSurface, borderColor: theme.cardBorder }]}
            >
              <SapticAvatar3D config={avatarConfig} size={30} mode={avatarMode} interactive={false} />
            </Pressable>
          </View>

          {/* Active Tab Screen */}
          <View style={styles.flex}>
            {activeTab === 'dashboard' && (
              <DashboardScreen
                theme={theme}
                snapshot={snapshot}
                syncing={syncing}
                avatarMode={avatarMode}
                onRefresh={refreshSnapshot}
                onNavigateTab={(t) => switchTab(t)}
                onOpenAvatarStudio={() => switchTab('settings')}
              />
            )}
            {activeTab === 'tasks' && (
              <TasksScreen
                theme={theme}
                tasks={snapshot?.tasks?.all || []}
                avatarConfig={avatarConfig}
                onChanged={refreshSnapshot}
                onNotify={showToast}
              />
            )}
            {activeTab === 'chat' && (
              <ChatScreen
                theme={theme}
                messages={messages}
                avatarConfig={avatarConfig}
                inFlight={chatInFlight}
                onSend={handleSendChat}
              />
            )}
            {activeTab === 'calendar' && (
              <CalendarScreen
                theme={theme}
                events={snapshot?.calendar?.events || []}
                reminders={snapshot?.reminders?.reminders || []}
                calendarSynced={Boolean(snapshot?.calendar?.is_connected)}
                avatarConfig={avatarConfig}
                onChanged={refreshSnapshot}
                onNotify={showToast}
                onQuickPrompt={(p) => {
                  switchTab('chat');
                  handleSendChat(p);
                }}
              />
            )}
            {activeTab === 'cloudy' && (
              <CloudyListsScreen
                theme={theme}
                lists={snapshot?.lists || []}
                bubbles={snapshot?.cloudy?.bubbles || []}
                avatarConfig={avatarConfig}
                onChanged={refreshSnapshot}
                onNotify={showToast}
              />
            )}
            {activeTab === 'settings' && (
              <SettingsAndAvatarScreen
                theme={theme}
                snapshot={snapshot}
                chatId={auth.chatId}
                avatarConfig={avatarConfig}
                onUpdateLocalAvatar={setAvatarConfig}
                onChangeTheme={(t) => {
                  setThemeKey(t);
                  setSecureItem(STORAGE_KEYS.THEME, t);
                }}
                onToggleLargerText={setLargerText}
                onChanged={refreshSnapshot}
                onLogout={handleLogout}
                onNotify={showToast}
              />
            )}
          </View>

          {/* Toast Notification */}
          {toast ? (
            <View style={[styles.toastPill, { backgroundColor: theme.inkPrimary }]}>
              <Text style={styles.toastTxt}>{toast}</Text>
            </View>
          ) : null}

          {/* Floating Liquid Glass Bottom Tab Bar */}
          <View style={styles.dockOuter} pointerEvents="box-none">
            <View
              style={[
                styles.dockBar,
                { backgroundColor: theme.glassBarBg, borderColor: theme.glassBarBorder },
              ]}
            >
              <View style={[StyleSheet.absoluteFill, { borderRadius: 32, overflow: 'hidden' }]} pointerEvents="none">
                <BlurView intensity={45} tint={theme.isDark ? 'dark' : 'light'} style={StyleSheet.absoluteFill} />
              </View>
              <Pressable onPress={() => switchTab('dashboard')} style={styles.tabBtn}>
                <Ionicons name={activeTab === 'dashboard' ? 'home' : 'home-outline'} size={21} color={activeTab === 'dashboard' ? theme.primary : theme.inkMuted} />
                <Text style={[styles.tabLbl, { color: activeTab === 'dashboard' ? theme.primary : theme.inkMuted }]}>Home</Text>
              </Pressable>

              <Pressable onPress={() => switchTab('tasks')} style={styles.tabBtn}>
                <Ionicons name={activeTab === 'tasks' ? 'checkbox' : 'checkbox-outline'} size={21} color={activeTab === 'tasks' ? theme.primary : theme.inkMuted} />
                <Text style={[styles.tabLbl, { color: activeTab === 'tasks' ? theme.primary : theme.inkMuted }]}>Tasks</Text>
              </Pressable>

              {/* Center Floating 3D Animated Chat Orb */}
              <Pressable onPress={() => switchTab('chat')} style={[styles.centerOrbWrap, { borderColor: theme.glassBarBorder, backgroundColor: theme.cardSurface }]}>
                <SapticAvatar3D
                  config={avatarConfig}
                  size={48}
                  mode={chatInFlight ? 'thinking' : activeTab === 'chat' ? 'celebrate' : 'idle'}
                  interactive={false}
                />
              </Pressable>

              <Pressable onPress={() => switchTab('calendar')} style={styles.tabBtn}>
                <Ionicons name={activeTab === 'calendar' ? 'calendar' : 'calendar-outline'} size={21} color={activeTab === 'calendar' ? theme.primary : theme.inkMuted} />
                <Text style={[styles.tabLbl, { color: activeTab === 'calendar' ? theme.primary : theme.inkMuted }]}>Agenda</Text>
              </Pressable>

              <Pressable onPress={() => switchTab('cloudy')} style={styles.tabBtn}>
                <Ionicons name={activeTab === 'cloudy' ? 'cloud' : 'cloud-outline'} size={21} color={activeTab === 'cloudy' ? theme.primary : theme.inkMuted} />
                <Text style={[styles.tabLbl, { color: activeTab === 'cloudy' ? theme.primary : theme.inkMuted }]}>Cloudy</Text>
              </Pressable>
            </View>
          </View>
        </SafeAreaView>
      </LinearGradient>
    </SafeAreaProvider>
  );
}

const styles = StyleSheet.create({
  flex: { flex: 1 },
  center: { flex: 1, alignItems: 'center', justifyContent: 'center' },
  topHeader: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: 16,
    paddingVertical: 10,
  },
  topPillBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 6,
    paddingHorizontal: 13,
    paddingVertical: 8,
    borderRadius: 99,
    borderWidth: 1,
  },
  brandRow: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  topCircleBtn: {
    width: 40,
    height: 40,
    borderRadius: 20,
    borderWidth: 1,
    alignItems: 'center',
    justifyContent: 'center',
  },
  toastPill: {
    position: 'absolute',
    bottom: 94,
    alignSelf: 'center',
    paddingHorizontal: 16,
    paddingVertical: 9,
    borderRadius: 99,
    zIndex: 40,
  },
  toastTxt: { color: '#FFF', fontSize: 12.5, fontWeight: '700' },
  dockOuter: {
    position: 'absolute',
    left: 14,
    right: 14,
    bottom: 14,
    alignItems: 'center',
  },
  dockBar: {
    width: '100%',
    height: 64,
    borderRadius: 32,
    borderWidth: 1,
    overflow: 'visible',
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-around',
    paddingHorizontal: 8,
    shadowColor: '#1E293B',
    shadowOffset: { width: 0, height: 10 },
    shadowOpacity: 0.14,
    shadowRadius: 24,
    elevation: 10,
  },
  tabBtn: { alignItems: 'center', justifyContent: 'center', width: 54 },
  tabLbl: { fontSize: 10, fontWeight: '700', marginTop: 2 },
  centerOrbWrap: {
    width: 62,
    height: 62,
    borderRadius: 31,
    borderWidth: 2,
    marginTop: -22,
    alignItems: 'center',
    justifyContent: 'center',
    shadowColor: '#2563EB',
    shadowOffset: { width: 0, height: 8 },
    shadowOpacity: 0.25,
    shadowRadius: 16,
    elevation: 8,
  },
});
