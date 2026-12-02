import React from 'react';
import { Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { LiquidGlassCard } from '../components/LiquidGlass';
import { SapticAvatar3D, SapticAvatarLoader } from '../components/SapticAvatar3D';
import { ThemePalette } from '../theme/tokens';
import { AvatarActionMode, SyncSnapshot } from '../types/api';

interface Props {
  theme: ThemePalette;
  snapshot: SyncSnapshot | null;
  syncing: boolean;
  avatarMode: AvatarActionMode;
  onRefresh: () => void;
  onNavigateTab: (tab: 'tasks' | 'chat' | 'calendar' | 'cloudy') => void;
  onOpenAvatarStudio: () => void;
}

export const DashboardScreen: React.FC<Props> = ({
  theme,
  snapshot,
  syncing,
  avatarMode,
  onRefresh,
  onNavigateTab,
  onOpenAvatarStudio,
}) => {
  const s = theme.scale;
  const tasks = snapshot?.tasks?.all || [];
  const totalTasks = tasks.length;
  const doneTasks = tasks.filter((t) => t.status === 'done' || t.column === 'done').length;
  const pendingTasks = tasks.filter((t) => t.status !== 'done' && t.column !== 'done');
  const progressPct = totalTasks ? Math.round((doneTasks / totalTasks) * 100) : 0;

  const reminders = snapshot?.reminders?.reminders || [];
  const upcomingReminders = reminders.filter((r) => !r.completed).slice(0, 4);
  const events = snapshot?.calendar?.events || [];
  const upcomingEvents = events.slice(0, 4);
  const openLoops = snapshot?.open_loops || [];
  const profile = snapshot?.user_profile;
  const avCfg = profile?.avatar_config;
  const greeting = snapshot?.dashboard?.user_profile?.greeting || 'Welcome back';
  const username = profile?.username ? `@${profile.username}` : '';
  const publicUid = profile?.public_uid || '';

  return (
    <ScrollView contentContainerStyle={styles.scroll} showsVerticalScrollIndicator={false}>
      {/* Greeting & Identity Pill */}
      <View style={styles.headerBlock}>
        <View style={{ flex: 1 }}>
          <View style={styles.chipRow}>
            {username ? (
              <View style={[styles.idPill, { backgroundColor: theme.badgeBg }]}>
                <Text style={[styles.idPillTxt, { color: theme.badgeText }]}>{username}</Text>
              </View>
            ) : null}
            {publicUid ? (
              <View style={[styles.idPill, { backgroundColor: theme.badgeBg }]}>
                <Text style={[styles.idPillTxt, { color: theme.inkMuted }]}>{publicUid}</Text>
              </View>
            ) : null}
          </View>
          <Text style={[styles.h1, { color: theme.inkPrimary, fontSize: 27 * s }]}>
            {greeting.charAt(0).toUpperCase() + greeting.slice(1)}
          </Text>
          <Text style={[styles.sub, { color: theme.inkMuted, fontSize: 13 * s }]}>
            {upcomingReminders.length} upcoming reminders · {pendingTasks.length} tasks left · {upcomingEvents.length} events
          </Text>
        </View>
        <Pressable onPress={onRefresh} style={[styles.syncBtn, { borderColor: theme.cardBorder, backgroundColor: theme.cardSurface }]}>
          {syncing ? (
            <SapticAvatarLoader config={avCfg} size={26} mode="thinking" />
          ) : (
            <Ionicons name="refresh" size={18} color={theme.primary} />
          )}
        </Pressable>
      </View>

      {/* Hero Companion & Progress Card */}
      <LiquidGlassCard theme={theme} highlight>
        <View style={styles.heroRow}>
          <View style={{ flex: 1, gap: 8 }}>
            <Text style={[styles.cardKicker, { color: theme.primary }]}>LIVE 3D COMPANION</Text>
            <Text style={[styles.heroTitle, { color: theme.inkPrimary, fontSize: 18 * s }]}>
              {totalTasks
                ? `${progressPct}% Daily Flow Complete`
                : 'Ready to track your day'}
            </Text>
            <View style={styles.progressTrack}>
              <View style={[styles.progressFill, { width: `${progressPct}%`, backgroundColor: theme.primary }]} />
            </View>
            <View style={styles.actionRow}>
              <Pressable onPress={() => onNavigateTab('chat')} style={[styles.ctaPill, { backgroundColor: theme.primary }]}>
                <Text style={styles.ctaTxt}>Ask SapticAI</Text>
              </Pressable>
              <Pressable onPress={onOpenAvatarStudio} style={[styles.ghostPill, { borderColor: theme.cardBorder }]}>
                <Text style={[styles.ghostTxt, { color: theme.inkPrimary }]}>Customize 3D</Text>
              </Pressable>
            </View>
          </View>
          <SapticAvatar3D
            config={avCfg}
            size={92}
            mode={syncing ? 'thinking' : avatarMode}
            onPress={onOpenAvatarStudio}
          />
        </View>
      </LiquidGlassCard>

      {/* Quick Stats Grid */}
      <View style={styles.statsGrid}>
        <Pressable style={styles.statWrap} onPress={() => onNavigateTab('calendar')}>
          <LiquidGlassCard theme={theme}>
            <Ionicons name="alarm-outline" size={20} color={theme.primary} />
            <Text style={[styles.statNum, { color: theme.inkPrimary }]}>{upcomingReminders.length}</Text>
            <Text style={[styles.statLbl, { color: theme.inkMuted }]}>Upcoming Reminders</Text>
          </LiquidGlassCard>
        </Pressable>
        <Pressable style={styles.statWrap} onPress={() => onNavigateTab('tasks')}>
          <LiquidGlassCard theme={theme}>
            <Ionicons name="checkbox-outline" size={20} color={theme.accent} />
            <Text style={[styles.statNum, { color: theme.inkPrimary }]}>{pendingTasks.length}</Text>
            <Text style={[styles.statLbl, { color: theme.inkMuted }]}>Pending Tasks</Text>
          </LiquidGlassCard>
        </Pressable>
        <Pressable style={styles.statWrap} onPress={() => onNavigateTab('cloudy')}>
          <LiquidGlassCard theme={theme}>
            <Ionicons name="cloud-outline" size={20} color={theme.primary} />
            <Text style={[styles.statNum, { color: theme.inkPrimary }]}>
              {snapshot?.cloudy?.bubbles?.length || 0}
            </Text>
            <Text style={[styles.statLbl, { color: theme.inkMuted }]}>Cloudy Clusters</Text>
          </LiquidGlassCard>
        </Pressable>
      </View>

      {/* Upcoming Reminders & Schedule */}
      <LiquidGlassCard theme={theme}>
        <View style={styles.secHead}>
          <Text style={[styles.secTitle, { color: theme.inkPrimary, fontSize: 16 * s }]}>
            Upcoming Reminders & Schedule
          </Text>
          <Pressable onPress={() => onNavigateTab('calendar')}>
            <Text style={[styles.secLink, { color: theme.primary }]}>Open All</Text>
          </Pressable>
        </View>
        {upcomingReminders.length === 0 && upcomingEvents.length === 0 ? (
          <Text style={[styles.emptyTxt, { color: theme.inkMuted }]}>
            No upcoming items yet. Tap Chat or Calendar to schedule one.
          </Text>
        ) : (
          <View style={{ gap: 10 }}>
            {upcomingEvents.map((ev) => (
              <View key={ev.id} style={[styles.itemRow, { borderColor: theme.cardBorder }]}>
                <View style={[styles.timeTag, { backgroundColor: theme.badgeBg }]}>
                  <Text style={[styles.timeTagTxt, { color: theme.badgeText }]}>
                    {String(ev.start || '').includes('T') ? String(ev.start).split('T')[1].slice(0, 5) : 'Event'}
                  </Text>
                </View>
                <View style={{ flex: 1 }}>
                  <Text style={[styles.itemTitle, { color: theme.inkPrimary }]}>{ev.title}</Text>
                  <Text style={[styles.itemSub, { color: theme.inkMuted }]}>{ev.description || ev.source || 'Calendar'}</Text>
                </View>
              </View>
            ))}
            {upcomingReminders.map((rm) => (
              <View key={rm.id} style={[styles.itemRow, { borderColor: theme.cardBorder }]}>
                <View style={[styles.timeTag, { backgroundColor: theme.badgeBg }]}>
                  <Text style={[styles.timeTagTxt, { color: theme.badgeText }]}>
                    {rm.due_time ? String(rm.due_time).slice(0, 5) : rm.due_date || 'Soon'}
                  </Text>
                </View>
                <View style={{ flex: 1 }}>
                  <Text style={[styles.itemTitle, { color: theme.inkPrimary }]}>{rm.title}</Text>
                  <Text style={[styles.itemSub, { color: theme.inkMuted }]}>
                    {rm.due_date || 'Scheduled'} · {rm.category || 'reminder'}
                  </Text>
                </View>
              </View>
            ))}
          </View>
        )}
      </LiquidGlassCard>

      {/* Upcoming Tasks */}
      <LiquidGlassCard theme={theme}>
        <View style={styles.secHead}>
          <Text style={[styles.secTitle, { color: theme.inkPrimary, fontSize: 16 * s }]}>
            Tasks in Progress
          </Text>
          <Pressable onPress={() => onNavigateTab('tasks')}>
            <Text style={[styles.secLink, { color: theme.primary }]}>Board</Text>
          </Pressable>
        </View>
        {pendingTasks.length === 0 ? (
          <Text style={[styles.emptyTxt, { color: theme.inkMuted }]}>
            All caught up! Add a task in the Tasks tab.
          </Text>
        ) : (
          <View style={{ gap: 8 }}>
            {pendingTasks.slice(0, 4).map((t) => (
              <View key={t.id} style={[styles.itemRow, { borderColor: theme.cardBorder }]}>
                <Ionicons name="ellipse-outline" size={16} color={theme.primary} />
                <Text style={[styles.itemTitle, { color: theme.inkPrimary, flex: 1 }]} numberOfLines={1}>
                  {t.title}
                </Text>
                <View style={[styles.timeTag, { backgroundColor: theme.badgeBg }]}>
                  <Text style={[styles.timeTagTxt, { color: theme.badgeText }]}>{(t.priority || 'medium').toUpperCase()}</Text>
                </View>
              </View>
            ))}
          </View>
        )}
      </LiquidGlassCard>

      {/* Open Loops / Commitments (Synced from Contact Memory) */}
      <LiquidGlassCard theme={theme}>
        <View style={styles.secHead}>
          <Text style={[styles.secTitle, { color: theme.inkPrimary, fontSize: 16 * s }]}>
            Open Loops with People
          </Text>
        </View>
        {openLoops.length === 0 ? (
          <Text style={[styles.emptyTxt, { color: theme.inkMuted }]}>
            Follow-ups and promises mentioned in Telegram or App will appear here automatically.
          </Text>
        ) : (
          <View style={{ gap: 8 }}>
            {openLoops.slice(0, 4).map((lp) => (
              <View key={lp.id} style={[styles.itemRow, { borderColor: theme.cardBorder }]}>
                <Ionicons name="people-outline" size={16} color={theme.accent} />
                <View style={{ flex: 1 }}>
                  <Text style={[styles.itemTitle, { color: theme.inkPrimary }]}>{lp.person}</Text>
                  <Text style={[styles.itemSub, { color: theme.inkMuted }]}>{lp.commitment}</Text>
                </View>
              </View>
            ))}
          </View>
        )}
      </LiquidGlassCard>
    </ScrollView>
  );
};

const styles = StyleSheet.create({
  scroll: { padding: 16, paddingBottom: 118, gap: 14 },
  headerBlock: { flexDirection: 'row', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12 },
  chipRow: { flexDirection: 'row', gap: 6, flexWrap: 'wrap', marginBottom: 4 },
  idPill: { paddingHorizontal: 9, paddingVertical: 3, borderRadius: 99 },
  idPillTxt: { fontSize: 11, fontWeight: '700' },
  h1: { fontWeight: '800', letterSpacing: -0.5 },
  sub: { marginTop: 4, lineHeight: 18 },
  syncBtn: { width: 42, height: 42, borderRadius: 21, borderWidth: 1, alignItems: 'center', justifyContent: 'center' },
  heroRow: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  cardKicker: { fontSize: 10.5, fontWeight: '800', letterSpacing: 0.8 },
  heroTitle: { fontWeight: '800' },
  progressTrack: { height: 7, borderRadius: 99, backgroundColor: 'rgba(148,163,184,0.22)', overflow: 'hidden' },
  progressFill: { height: '100%', borderRadius: 99 },
  actionRow: { flexDirection: 'row', gap: 8, marginTop: 4 },
  ctaPill: { paddingHorizontal: 14, paddingVertical: 8, borderRadius: 99 },
  ctaTxt: { color: '#FFF', fontSize: 12.5, fontWeight: '700' },
  ghostPill: { paddingHorizontal: 12, paddingVertical: 8, borderRadius: 99, borderWidth: 1 },
  ghostTxt: { fontSize: 12.5, fontWeight: '700' },
  statsGrid: { flexDirection: 'row', gap: 10 },
  statWrap: { flex: 1 },
  statNum: { fontSize: 22, fontWeight: '800', marginTop: 6 },
  statLbl: { fontSize: 11, fontWeight: '600', marginTop: 2 },
  secHead: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 },
  secTitle: { fontWeight: '800' },
  secLink: { fontSize: 12.5, fontWeight: '700' },
  emptyTxt: { fontSize: 13, lineHeight: 19 },
  itemRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 10,
    paddingVertical: 8,
    borderBottomWidth: StyleSheet.hairlineWidth,
  },
  timeTag: { paddingHorizontal: 8, paddingVertical: 4, borderRadius: 10 },
  timeTagTxt: { fontSize: 11, fontWeight: '700' },
  itemTitle: { fontSize: 13.5, fontWeight: '700' },
  itemSub: { fontSize: 11.5, marginTop: 1 },
});
