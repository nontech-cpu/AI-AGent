import React, { useState } from 'react';
import { Modal, Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { LiquidGlassCard } from '../components/LiquidGlass';
import { SapticAvatarLoader } from '../components/SapticAvatar3D';
import { ThemePalette } from '../theme/tokens';
import { AvatarConfig, CalendarEvent, ReminderItem } from '../types/api';
import { sapticApi } from '../services/api';

interface Props {
  theme: ThemePalette;
  events: CalendarEvent[];
  reminders: ReminderItem[];
  calendarSynced: boolean;
  avatarConfig?: AvatarConfig;
  onChanged: () => Promise<void>;
  onNotify: (msg: string) => void;
  onQuickPrompt: (prompt: string) => void;
}

export const CalendarScreen: React.FC<Props> = ({
  theme,
  events,
  reminders,
  calendarSynced,
  avatarConfig,
  onChanged,
  onNotify,
  onQuickPrompt,
}) => {
  const [mode, setMode] = useState<'events' | 'reminders'>('events');
  const [busyId, setBusyId] = useState<string | number | null>(null);
  const [remModal, setRemModal] = useState(false);
  const [evModal, setEvModal] = useState(false);

  const todayIso = new Date().toISOString().slice(0, 10);
  const [rTitle, setRTitle] = useState('');
  const [rDate, setRDate] = useState(todayIso);
  const [rTime, setRTime] = useState('18:00');

  const [eTitle, setETitle] = useState('');
  const [eDate, setEDate] = useState(todayIso);
  const [eTime, setETime] = useState('15:00');
  const [eDur, setEDur] = useState('30');

  const handleToggleReminder = async (rem: ReminderItem) => {
    setBusyId(rem.id);
    try {
      await sapticApi.updateReminder(rem.id, !rem.completed);
      await onChanged();
    } catch (e: any) {
      onNotify(e?.message || 'Update failed');
    } finally {
      setBusyId(null);
    }
  };

  const handleDeleteReminder = async (id: number) => {
    setBusyId(id);
    try {
      await sapticApi.deleteReminder(id);
      await onChanged();
      onNotify('Reminder deleted');
    } catch (e: any) {
      onNotify(e?.message || 'Delete failed');
    } finally {
      setBusyId(null);
    }
  };

  const handleCreateReminder = async () => {
    if (!rTitle.trim()) return onNotify('Enter reminder title');
    setBusyId('create_rem');
    try {
      await sapticApi.createReminder({ title: rTitle.trim(), due_date: rDate, due_time: rTime, category: 'reminder' });
      setRTitle('');
      setRemModal(false);
      await onChanged();
      onNotify('Reminder scheduled & synced');
    } catch (e: any) {
      onNotify(e?.message || 'Could not create reminder');
    } finally {
      setBusyId(null);
    }
  };

  const handleCreateEvent = async () => {
    if (!eTitle.trim()) return onNotify('Enter event title');
    setBusyId('create_ev');
    try {
      await sapticApi.createCalendarEvent({
        title: eTitle.trim(),
        start_iso: `${eDate}T${eTime}:00`,
        duration_minutes: parseInt(eDur, 10) || 30,
      });
      setETitle('');
      setEvModal(false);
      await onChanged();
      onNotify('Calendar event added');
    } catch (e: any) {
      onNotify(e?.message || 'Could not create event');
    } finally {
      setBusyId(null);
    }
  };

  return (
    <View style={{ flex: 1 }}>
      <ScrollView contentContainerStyle={styles.scroll} showsVerticalScrollIndicator={false}>
        <View style={styles.topRow}>
          <View>
            <Text style={[styles.title, { color: theme.inkPrimary, fontSize: 24 * theme.scale }]}>Agenda & Reminders</Text>
            <Text style={{ fontSize: 12, color: calendarSynced ? '#10B981' : theme.inkMuted, fontWeight: '700' }}>
              {calendarSynced ? 'Google Calendar Connected' : 'Local Synced Timeline'}
            </Text>
          </View>
          <Pressable
            onPress={() => (mode === 'events' ? setEvModal(true) : setRemModal(true))}
            style={[styles.addBtn, { backgroundColor: theme.primary }]}
          >
            <Ionicons name="add" size={20} color="#FFF" />
          </Pressable>
        </View>

        {/* Segmented Switch */}
        <View style={styles.segRow}>
          <Pressable
            onPress={() => setMode('events')}
            style={[
              styles.segPill,
              {
                backgroundColor: mode === 'events' ? theme.primary : theme.cardSurface,
                borderColor: mode === 'events' ? theme.primary : theme.cardBorder,
              },
            ]}
          >
            <Text style={{ color: mode === 'events' ? '#FFF' : theme.inkMuted, fontWeight: '700', fontSize: 12.5 }}>
              Events ({events.length})
            </Text>
          </Pressable>
          <Pressable
            onPress={() => setMode('reminders')}
            style={[
              styles.segPill,
              {
                backgroundColor: mode === 'reminders' ? theme.primary : theme.cardSurface,
                borderColor: mode === 'reminders' ? theme.primary : theme.cardBorder,
              },
            ]}
          >
            <Text style={{ color: mode === 'reminders' ? '#FFF' : theme.inkMuted, fontWeight: '700', fontSize: 12.5 }}>
              Reminders ({reminders.length})
            </Text>
          </Pressable>
        </View>

        {mode === 'events' ? (
          events.length === 0 ? (
            <LiquidGlassCard theme={theme}>
              <Text style={{ color: theme.inkMuted, fontSize: 13.5, marginBottom: 10 }}>
                No upcoming calendar events yet. Add an event or ask SapticAI to schedule one.
              </Text>
              <Pressable onPress={() => setEvModal(true)} style={[styles.inlineBtn, { backgroundColor: theme.primary }]}>
                <Text style={{ color: '#FFF', fontWeight: '700', fontSize: 13 }}>+ New Event</Text>
              </Pressable>
            </LiquidGlassCard>
          ) : (
            events.map((ev) => (
              <LiquidGlassCard key={ev.id} theme={theme}>
                <View style={styles.rowGap}>
                  <View style={[styles.badge, { backgroundColor: theme.badgeBg }]}>
                    <Text style={[styles.badgeTxt, { color: theme.badgeText }]}>
                      {String(ev.start || '').slice(0, 16).replace('T', ' ')}
                    </Text>
                  </View>
                  <View style={{ flex: 1 }}>
                    <Text style={{ color: theme.inkPrimary, fontWeight: '700', fontSize: 14.5 }}>{ev.title}</Text>
                    <Text style={{ color: theme.inkMuted, fontSize: 12, marginTop: 2 }}>{ev.description || ev.source || 'Scheduled'}</Text>
                  </View>
                </View>
              </LiquidGlassCard>
            ))
          )
        ) : reminders.length === 0 ? (
          <View style={{ gap: 10 }}>
            <LiquidGlassCard theme={theme}>
              <Text style={{ color: theme.inkPrimary, fontWeight: '800', fontSize: 16 }}>You don't have reminders yet.</Text>
              <Text style={{ color: theme.inkMuted, fontSize: 13, marginTop: 4, marginBottom: 12 }}>
                Tap + New Reminder or try an idea below in Chat.
              </Text>
              <Pressable onPress={() => setRemModal(true)} style={[styles.inlineBtn, { backgroundColor: theme.primary }]}>
                <Text style={{ color: '#FFF', fontWeight: '700', fontSize: 13 }}>+ New Reminder</Text>
              </Pressable>
            </LiquidGlassCard>
            {[
              { title: 'Just once', prompt: 'Remind me to call the plumber tomorrow at 10 AM' },
              { title: 'Every week', prompt: 'Every Monday at 9 AM, remind me to plan the week' },
            ].map((idea) => (
              <Pressable key={idea.title} onPress={() => onQuickPrompt(idea.prompt)}>
                <LiquidGlassCard theme={theme}>
                  <Text style={{ color: theme.inkPrimary, fontWeight: '700', fontSize: 14 }}>{idea.title}</Text>
                  <Text style={{ color: theme.inkMuted, fontSize: 12.5, marginTop: 2 }}>“{idea.prompt}”</Text>
                </LiquidGlassCard>
              </Pressable>
            ))}
          </View>
        ) : (
          reminders.map((rm) => (
            <LiquidGlassCard key={rm.id} theme={theme}>
              <View style={styles.rowGap}>
                <Pressable onPress={() => handleToggleReminder(rm)} disabled={busyId === rm.id}>
                  {busyId === rm.id ? (
                    <SapticAvatarLoader config={avatarConfig} size={22} />
                  ) : (
                    <Ionicons
                      name={rm.completed ? 'checkmark-circle' : 'alarm-outline'}
                      size={22}
                      color={rm.completed ? '#10B981' : theme.primary}
                    />
                  )}
                </Pressable>
                <View style={{ flex: 1 }}>
                  <Text
                    style={{
                      color: theme.inkPrimary,
                      fontWeight: '700',
                      fontSize: 14.5,
                      textDecorationLine: rm.completed ? 'line-through' : 'none',
                    }}
                  >
                    {rm.title}
                  </Text>
                  <Text style={{ color: theme.inkMuted, fontSize: 12, marginTop: 2 }}>
                    {rm.due_date || 'Today'} {rm.due_time ? `at ${String(rm.due_time).slice(0, 5)}` : ''}
                  </Text>
                </View>
                <Pressable onPress={() => handleDeleteReminder(rm.id)}>
                  <Ionicons name="trash-outline" size={18} color={theme.inkMuted} />
                </Pressable>
              </View>
            </LiquidGlassCard>
          ))
        )}
      </ScrollView>

      {/* New Reminder Modal */}
      <Modal visible={remModal} transparent animationType="slide" onRequestClose={() => setRemModal(false)}>
        <View style={styles.modalBg}>
          <View style={[styles.modalCard, { backgroundColor: theme.isDark ? '#1E293B' : '#FFF' }]}>
            <Text style={[styles.modalTitle, { color: theme.inkPrimary }]}>Schedule Reminder</Text>
            <TextInput value={rTitle} onChangeText={setRTitle} placeholder="e.g., Pay electricity bill" placeholderTextColor={theme.inkMuted} style={[styles.input, { color: theme.inkPrimary, borderColor: theme.cardBorder }]} />
            <View style={styles.rowGap}>
              <TextInput value={rDate} onChangeText={setRDate} placeholder="YYYY-MM-DD" placeholderTextColor={theme.inkMuted} style={[styles.input, { flex: 1, color: theme.inkPrimary, borderColor: theme.cardBorder }]} />
              <TextInput value={rTime} onChangeText={setRTime} placeholder="HH:MM" placeholderTextColor={theme.inkMuted} style={[styles.input, { flex: 1, color: theme.inkPrimary, borderColor: theme.cardBorder }]} />
            </View>
            <View style={styles.rowGap}>
              <Pressable onPress={() => setRemModal(false)} style={[styles.modalBtn, { borderColor: theme.cardBorder, borderWidth: 1 }]}>
                <Text style={{ color: theme.inkMuted, fontWeight: '700' }}>Cancel</Text>
              </Pressable>
              <Pressable onPress={handleCreateReminder} style={[styles.modalBtn, { backgroundColor: theme.primary }]}>
                {busyId === 'create_rem' ? <SapticAvatarLoader config={avatarConfig} size={22} label="Saving..." textColor="#FFF" /> : <Text style={{ color: '#FFF', fontWeight: '700' }}>Save</Text>}
              </Pressable>
            </View>
          </View>
        </View>
      </Modal>

      {/* New Event Modal */}
      <Modal visible={evModal} transparent animationType="slide" onRequestClose={() => setEvModal(false)}>
        <View style={styles.modalBg}>
          <View style={[styles.modalCard, { backgroundColor: theme.isDark ? '#1E293B' : '#FFF' }]}>
            <Text style={[styles.modalTitle, { color: theme.inkPrimary }]}>Schedule Calendar Event</Text>
            <TextInput value={eTitle} onChangeText={setETitle} placeholder="e.g., Design review call" placeholderTextColor={theme.inkMuted} style={[styles.input, { color: theme.inkPrimary, borderColor: theme.cardBorder }]} />
            <View style={styles.rowGap}>
              <TextInput value={eDate} onChangeText={setEDate} placeholder="YYYY-MM-DD" placeholderTextColor={theme.inkMuted} style={[styles.input, { flex: 1, color: theme.inkPrimary, borderColor: theme.cardBorder }]} />
              <TextInput value={eTime} onChangeText={setETime} placeholder="HH:MM" placeholderTextColor={theme.inkMuted} style={[styles.input, { flex: 1, color: theme.inkPrimary, borderColor: theme.cardBorder }]} />
              <TextInput value={eDur} onChangeText={setEDur} placeholder="30m" keyboardType="number-pad" placeholderTextColor={theme.inkMuted} style={[styles.input, { width: 64, color: theme.inkPrimary, borderColor: theme.cardBorder }]} />
            </View>
            <View style={styles.rowGap}>
              <Pressable onPress={() => setEvModal(false)} style={[styles.modalBtn, { borderColor: theme.cardBorder, borderWidth: 1 }]}>
                <Text style={{ color: theme.inkMuted, fontWeight: '700' }}>Cancel</Text>
              </Pressable>
              <Pressable onPress={handleCreateEvent} style={[styles.modalBtn, { backgroundColor: theme.primary }]}>
                {busyId === 'create_ev' ? <SapticAvatarLoader config={avatarConfig} size={22} label="Saving..." textColor="#FFF" /> : <Text style={{ color: '#FFF', fontWeight: '700' }}>Add Event</Text>}
              </Pressable>
            </View>
          </View>
        </View>
      </Modal>
    </View>
  );
};

const styles = StyleSheet.create({
  scroll: { padding: 16, paddingBottom: 118, gap: 12 },
  topRow: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' },
  title: { fontWeight: '800', letterSpacing: -0.5 },
  addBtn: { width: 38, height: 38, borderRadius: 19, alignItems: 'center', justifyContent: 'center' },
  segRow: { flexDirection: 'row', gap: 10 },
  segPill: { flex: 1, paddingVertical: 9, borderRadius: 99, borderWidth: 1, alignItems: 'center' },
  inlineBtn: { alignSelf: 'flex-start', paddingHorizontal: 14, paddingVertical: 9, borderRadius: 99 },
  rowGap: { flexDirection: 'row', alignItems: 'center', gap: 10 },
  badge: { paddingHorizontal: 8, paddingVertical: 5, borderRadius: 10 },
  badgeTxt: { fontSize: 11, fontWeight: '700' },
  modalBg: { flex: 1, backgroundColor: 'rgba(15,23,42,0.45)', justifyContent: 'flex-end' },
  modalCard: { padding: 20, borderTopLeftRadius: 26, borderTopRightRadius: 26, gap: 12 },
  modalTitle: { fontSize: 18, fontWeight: '800' },
  input: { borderWidth: 1, borderRadius: 14, paddingHorizontal: 12, paddingVertical: 11, fontSize: 14 },
  modalBtn: { flex: 1, paddingVertical: 12, borderRadius: 14, alignItems: 'center' },
});
