import React, { useState } from 'react';
import { Modal, Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { LiquidGlassCard } from '../components/LiquidGlass';
import { SapticAvatarLoader } from '../components/SapticAvatar3D';
import { ThemePalette } from '../theme/tokens';
import { AvatarConfig, TaskItem } from '../types/api';
import { sapticApi } from '../services/api';

interface Props {
  theme: ThemePalette;
  tasks: TaskItem[];
  avatarConfig?: AvatarConfig;
  onChanged: () => Promise<void>;
  onNotify: (msg: string) => void;
}

const COLUMNS = ['all', 'today', 'this_week', 'queue', 'done'] as const;

export const TasksScreen: React.FC<Props> = ({ theme, tasks, avatarConfig, onChanged, onNotify }) => {
  const [filter, setFilter] = useState<(typeof COLUMNS)[number]>('all');
  const [busyId, setBusyId] = useState<number | 'ai' | 'add' | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [title, setTitle] = useState('');
  const [col, setCol] = useState<'today' | 'this_week' | 'queue'>('today');
  const [priority, setPriority] = useState<'high' | 'medium' | 'low'>('medium');

  const filtered = filter === 'all' ? tasks : tasks.filter((t) => (t.column || t.status) === filter);

  const handleMove = async (task: TaskItem) => {
    const nextCol = (task.column || task.status) === 'done' ? 'today' : 'done';
    setBusyId(task.id);
    try {
      await sapticApi.moveTask(task.id, nextCol);
      await onChanged();
    } catch (e: any) {
      onNotify(e?.message || 'Task update failed');
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (task: TaskItem) => {
    setBusyId(task.id);
    try {
      await sapticApi.deleteTask(task.id);
      await onChanged();
      onNotify('Task removed');
    } catch (e: any) {
      onNotify(e?.message || 'Delete failed');
    } finally {
      setBusyId(null);
    }
  };

  const handleCreate = async () => {
    if (!title.trim()) return onNotify('Enter a task title');
    setBusyId('add');
    try {
      await sapticApi.createTask(title.trim(), col, priority);
      setTitle('');
      setModalOpen(false);
      await onChanged();
      onNotify('Task created & synced to Cloudy');
    } catch (e: any) {
      onNotify(e?.message || 'Creation failed');
    } finally {
      setBusyId(null);
    }
  };

  const handleAiGenerate = async () => {
    setBusyId('ai');
    try {
      const r = await sapticApi.generateAiTasks();
      await onChanged();
      onNotify(`Generated ${r.generated_count || 0} smart tasks from memory`);
    } catch (e: any) {
      onNotify(e?.message || 'AI generation failed');
    } finally {
      setBusyId(null);
    }
  };

  return (
    <View style={{ flex: 1 }}>
      <ScrollView contentContainerStyle={styles.scroll} showsVerticalScrollIndicator={false}>
        <View style={styles.topRow}>
          <Text style={[styles.title, { color: theme.inkPrimary, fontSize: 25 * theme.scale }]}>Tasks</Text>
          <View style={styles.btnRow}>
            <Pressable
              onPress={handleAiGenerate}
              disabled={busyId === 'ai'}
              style={[styles.pillBtn, { borderColor: theme.cardBorder, backgroundColor: theme.cardSurface }]}
            >
              {busyId === 'ai' ? (
                <SapticAvatarLoader config={avatarConfig} size={22} label="AI..." textColor={theme.primary} />
              ) : (
                <>
                  <Ionicons name="sparkles" size={14} color={theme.primary} />
                  <Text style={[styles.pillTxt, { color: theme.primary }]}>AI Plan</Text>
                </>
              )}
            </Pressable>
            <Pressable onPress={() => setModalOpen(true)} style={[styles.pillBtn, { backgroundColor: theme.primary, borderColor: theme.primary }]}>
              <Ionicons name="add" size={16} color="#FFF" />
              <Text style={[styles.pillTxt, { color: '#FFF' }]}>New</Text>
            </Pressable>
          </View>
        </View>

        <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={styles.filterRow}>
          {COLUMNS.map((c) => {
            const active = filter === c;
            return (
              <Pressable
                key={c}
                onPress={() => setFilter(c)}
                style={[
                  styles.filterPill,
                  {
                    backgroundColor: active ? theme.primary : theme.cardSurface,
                    borderColor: active ? theme.primary : theme.cardBorder,
                  },
                ]}
              >
                <Text style={{ color: active ? '#FFF' : theme.inkMuted, fontWeight: '700', fontSize: 12 }}>
                  {c.replace('_', ' ').toUpperCase()}
                </Text>
              </Pressable>
            );
          })}
        </ScrollView>

        {filtered.length === 0 ? (
          <LiquidGlassCard theme={theme}>
            <Text style={{ color: theme.inkMuted, fontSize: 13.5 }}>
              No tasks in this column yet. Tap New or AI Plan.
            </Text>
          </LiquidGlassCard>
        ) : (
          filtered.map((t) => {
            const isDone = (t.column || t.status) === 'done';
            return (
              <LiquidGlassCard key={t.id} theme={theme}>
                <View style={styles.taskRow}>
                  <Pressable onPress={() => handleMove(t)} disabled={busyId === t.id} hitSlop={8}>
                    {busyId === t.id ? (
                      <SapticAvatarLoader config={avatarConfig} size={22} />
                    ) : (
                      <Ionicons
                        name={isDone ? 'checkmark-circle' : 'ellipse-outline'}
                        size={22}
                        color={isDone ? '#10B981' : theme.primary}
                      />
                    )}
                  </Pressable>
                  <View style={{ flex: 1 }}>
                    <Text
                      style={[
                        styles.taskTitle,
                        { color: theme.inkPrimary, textDecorationLine: isDone ? 'line-through' : 'none' },
                      ]}
                    >
                      {t.title}
                    </Text>
                    <Text style={{ fontSize: 11.5, color: theme.inkMuted, marginTop: 2 }}>
                      {(t.column || t.status).replace('_', ' ')} · {(t.priority || 'medium').toUpperCase()}
                    </Text>
                  </View>
                  <Pressable onPress={() => handleDelete(t)} hitSlop={8}>
                    <Ionicons name="trash-outline" size={18} color={theme.inkMuted} />
                  </Pressable>
                </View>
              </LiquidGlassCard>
            );
          })
        )}
      </ScrollView>

      <Modal visible={modalOpen} transparent animationType="slide" onRequestClose={() => setModalOpen(false)}>
        <View style={styles.modalBackdrop}>
          <View style={[styles.modalCard, { backgroundColor: theme.isDark ? '#1E293B' : '#FFFFFF' }]}>
            <Text style={[styles.modalTitle, { color: theme.inkPrimary }]}>Create Synced Task</Text>
            <TextInput
              value={title}
              onChangeText={setTitle}
              placeholder="e.g., Ship production mobile build"
              placeholderTextColor={theme.inkMuted}
              style={[styles.input, { color: theme.inkPrimary, borderColor: theme.cardBorder }]}
            />
            <View style={styles.filterRow}>
              {(['today', 'this_week', 'queue'] as const).map((c) => (
                <Pressable
                  key={c}
                  onPress={() => setCol(c)}
                  style={[styles.filterPill, { backgroundColor: col === c ? theme.primary : 'transparent', borderColor: theme.cardBorder }]}
                >
                  <Text style={{ color: col === c ? '#FFF' : theme.inkMuted, fontSize: 12, fontWeight: '700' }}>
                    {c.replace('_', ' ')}
                  </Text>
                </Pressable>
              ))}
            </View>
            <View style={styles.filterRow}>
              {(['high', 'medium', 'low'] as const).map((p) => (
                <Pressable
                  key={p}
                  onPress={() => setPriority(p)}
                  style={[styles.filterPill, { backgroundColor: priority === p ? theme.accent : 'transparent', borderColor: theme.cardBorder }]}
                >
                  <Text style={{ color: priority === p ? '#FFF' : theme.inkMuted, fontSize: 12, fontWeight: '700' }}>
                    {p}
                  </Text>
                </Pressable>
              ))}
            </View>
            <View style={styles.btnRow}>
              <Pressable onPress={() => setModalOpen(false)} style={[styles.pillBtn, { borderColor: theme.cardBorder, flex: 1 }]}>
                <Text style={{ color: theme.inkMuted, fontWeight: '700' }}>Cancel</Text>
              </Pressable>
              <Pressable onPress={handleCreate} disabled={busyId === 'add'} style={[styles.pillBtn, { backgroundColor: theme.primary, borderColor: theme.primary, flex: 1 }]}>
                {busyId === 'add' ? (
                  <SapticAvatarLoader config={avatarConfig} size={22} label="Saving..." textColor="#FFF" />
                ) : (
                  <Text style={{ color: '#FFF', fontWeight: '700' }}>Save Task</Text>
                )}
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
  btnRow: { flexDirection: 'row', gap: 8 },
  pillBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 5,
    paddingHorizontal: 13,
    paddingVertical: 8,
    borderRadius: 99,
    borderWidth: 1,
  },
  pillTxt: { fontSize: 12.5, fontWeight: '700' },
  filterRow: { flexDirection: 'row', gap: 8, paddingVertical: 4 },
  filterPill: { paddingHorizontal: 12, paddingVertical: 7, borderRadius: 99, borderWidth: 1 },
  taskRow: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  taskTitle: { fontSize: 14.5, fontWeight: '700' },
  modalBackdrop: { flex: 1, backgroundColor: 'rgba(15,23,42,0.45)', justifyContent: 'flex-end' },
  modalCard: { padding: 20, borderTopLeftRadius: 26, borderTopRightRadius: 26, gap: 14 },
  modalTitle: { fontSize: 18, fontWeight: '800' },
  input: { borderWidth: 1, borderRadius: 14, paddingHorizontal: 14, paddingVertical: 11, fontSize: 14 },
});
