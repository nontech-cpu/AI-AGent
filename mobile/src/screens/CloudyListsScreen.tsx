import React, { useState } from 'react';
import { Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { LiquidGlassCard } from '../components/LiquidGlass';
import { SapticAvatarLoader } from '../components/SapticAvatar3D';
import { ThemePalette } from '../theme/tokens';
import { AvatarConfig, CloudyBubble, SmartList } from '../types/api';
import { sapticApi } from '../services/api';

interface Props {
  theme: ThemePalette;
  lists: SmartList[];
  bubbles: CloudyBubble[];
  avatarConfig?: AvatarConfig;
  initialSubTab?: 'lists' | 'cloudy';
  onChanged: () => Promise<void>;
  onNotify: (msg: string) => void;
}

export const CloudyListsScreen: React.FC<Props> = ({
  theme,
  lists,
  bubbles,
  avatarConfig,
  initialSubTab = 'lists',
  onChanged,
  onNotify,
}) => {
  const [subTab, setSubTab] = useState<'lists' | 'cloudy'>(initialSubTab);
  const [selectedSlug, setSelectedSlug] = useState<string>(bubbles[0]?.slug || 'everything');
  const [newListName, setNewListName] = useState('');
  const [newMemTitle, setNewMemTitle] = useState('');
  const [newMemContent, setNewMemContent] = useState('');
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const activeBubble = bubbles.find((b) => b.slug === selectedSlug) || bubbles[0];

  const handleToggleItem = async (itemId: number, checked: boolean) => {
    setBusyKey(`it_${itemId}`);
    try {
      await sapticApi.toggleListItem(itemId, !checked);
      await onChanged();
    } catch (e: any) {
      onNotify(e?.message || 'Update failed');
    } finally {
      setBusyKey(null);
    }
  };

  const handleCreateList = async () => {
    if (!newListName.trim()) return;
    setBusyKey('add_list');
    try {
      await sapticApi.createList(newListName.trim(), 'general', []);
      setNewListName('');
      await onChanged();
      onNotify('Smart list synced');
    } catch (e: any) {
      onNotify(e?.message || 'List creation failed');
    } finally {
      setBusyKey(null);
    }
  };

  const handleSaveCloudyMemory = async () => {
    if (!newMemTitle.trim()) return onNotify('Enter memory title');
    setBusyKey('add_mem');
    try {
      await sapticApi.saveCloudyMemory(
        newMemTitle.trim(),
        newMemContent.trim() || newMemTitle.trim(),
        activeBubble?.slug || 'everything'
      );
      setNewMemTitle('');
      setNewMemContent('');
      await onChanged();
      onNotify('Saved to Cloudy Neural Graph');
    } catch (e: any) {
      onNotify(e?.message || 'Memory save failed');
    } finally {
      setBusyKey(null);
    }
  };

  const handleDeleteNode = async (rawId: number) => {
    setBusyKey(`del_${rawId}`);
    try {
      await sapticApi.deleteCloudyMemory(rawId);
      await onChanged();
      onNotify('Memory node deleted');
    } catch (e: any) {
      onNotify(e?.message || 'Delete failed');
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <ScrollView contentContainerStyle={styles.scroll} showsVerticalScrollIndicator={false}>
      <Text style={[styles.title, { color: theme.inkPrimary, fontSize: 24 * theme.scale }]}>
        {subTab === 'lists' ? 'Smart Lists' : 'Super Saptic · Cloudy'}
      </Text>

      <View style={styles.segRow}>
        <Pressable
          onPress={() => setSubTab('lists')}
          style={[
            styles.segPill,
            { backgroundColor: subTab === 'lists' ? theme.primary : theme.cardSurface, borderColor: subTab === 'lists' ? theme.primary : theme.cardBorder },
          ]}
        >
          <Text style={{ color: subTab === 'lists' ? '#FFF' : theme.inkMuted, fontWeight: '700', fontSize: 12.5 }}>
            Lists ({lists.length})
          </Text>
        </Pressable>
        <Pressable
          onPress={() => setSubTab('cloudy')}
          style={[
            styles.segPill,
            { backgroundColor: subTab === 'cloudy' ? theme.primary : theme.cardSurface, borderColor: subTab === 'cloudy' ? theme.primary : theme.cardBorder },
          ]}
        >
          <Text style={{ color: subTab === 'cloudy' ? '#FFF' : theme.inkMuted, fontWeight: '700', fontSize: 12.5 }}>
            ☁️ Cloudy ({bubbles.length})
          </Text>
        </Pressable>
      </View>

      {subTab === 'lists' ? (
        <View style={{ gap: 12 }}>
          <LiquidGlassCard theme={theme}>
            <View style={styles.inputRow}>
              <TextInput
                value={newListName}
                onChangeText={setNewListName}
                placeholder="New list (e.g., Trip Packing)..."
                placeholderTextColor={theme.inkMuted}
                style={[styles.input, { flex: 1, color: theme.inkPrimary, borderColor: theme.cardBorder }]}
              />
              <Pressable onPress={handleCreateList} disabled={busyKey === 'add_list'} style={[styles.smallBtn, { backgroundColor: theme.primary }]}>
                {busyKey === 'add_list' ? <SapticAvatarLoader config={avatarConfig} size={22} /> : <Text style={styles.smallBtnTxt}>Create</Text>}
              </Pressable>
            </View>
          </LiquidGlassCard>

          {lists.length === 0 ? (
            <LiquidGlassCard theme={theme}>
              <Text style={{ color: theme.inkMuted }}>No lists yet. Create one above or tell Chat!</Text>
            </LiquidGlassCard>
          ) : (
            lists.map((l) => (
              <LiquidGlassCard key={l.id} theme={theme}>
                <Text style={{ color: theme.inkPrimary, fontWeight: '800', fontSize: 15.5, marginBottom: 8 }}>{l.name}</Text>
                {(l.items || []).length === 0 ? (
                  <Text style={{ color: theme.inkMuted, fontSize: 12.5 }}>No items yet</Text>
                ) : (
                  (l.items || []).map((it) => (
                    <Pressable key={it.id} onPress={() => handleToggleItem(it.id, it.checked)} style={styles.listItemRow}>
                      <Ionicons
                        name={it.checked ? 'checkbox' : 'square-outline'}
                        size={19}
                        color={it.checked ? '#10B981' : theme.primary}
                      />
                      <Text
                        style={{
                          color: theme.inkPrimary,
                          fontSize: 14,
                          flex: 1,
                          textDecorationLine: it.checked ? 'line-through' : 'none',
                        }}
                      >
                        {it.title}
                      </Text>
                    </Pressable>
                  ))
                )}
              </LiquidGlassCard>
            ))
          )}
        </View>
      ) : (
        <View style={{ gap: 12 }}>
          <View style={styles.bubbleGrid}>
            {bubbles.map((b) => {
              const sel = b.slug === (activeBubble?.slug || selectedSlug);
              return (
                <Pressable
                  key={b.slug}
                  onPress={() => setSelectedSlug(b.slug)}
                  style={[
                    styles.bubbleCard,
                    {
                      backgroundColor: sel ? b.color_hex + '22' : theme.cardSurface,
                      borderColor: sel ? b.color_hex : theme.cardBorder,
                    },
                  ]}
                >
                  <Text style={{ fontSize: 14, fontWeight: '800', color: theme.inkPrimary }}>☁️ {b.name}</Text>
                  <Text style={{ fontSize: 11.5, color: theme.inkMuted, marginTop: 4 }}>
                    {b.count} nodes · {b.coherence}%
                  </Text>
                </Pressable>
              );
            })}
          </View>

          {activeBubble && (
            <LiquidGlassCard theme={theme} highlight>
              <Text style={{ color: theme.inkPrimary, fontWeight: '800', fontSize: 16 }}>
                ☁️ {activeBubble.name} ({activeBubble.count} nodes)
              </Text>
              <Text style={{ color: theme.inkMuted, fontSize: 12.5, marginTop: 4 }}>{activeBubble.summary}</Text>

              <View style={{ gap: 8, marginTop: 12 }}>
                {(activeBubble.items || []).slice(0, 10).map((n) => (
                  <View key={n.id} style={[styles.nodeRow, { borderColor: theme.cardBorder }]}>
                    <View style={{ flex: 1 }}>
                      <Text style={{ color: theme.inkPrimary, fontWeight: '700', fontSize: 13 }}>{n.title}</Text>
                      {n.content ? <Text style={{ color: theme.inkMuted, fontSize: 11.5 }}>{n.content}</Text> : null}
                    </View>
                    {n.deletable && n.raw_id ? (
                      <Pressable onPress={() => handleDeleteNode(n.raw_id!)}>
                        <Ionicons name="close-circle-outline" size={19} color={theme.inkMuted} />
                      </Pressable>
                    ) : null}
                  </View>
                ))}
              </View>
            </LiquidGlassCard>
          )}

          <LiquidGlassCard theme={theme}>
            <Text style={{ color: theme.inkPrimary, fontWeight: '800', fontSize: 14.5, marginBottom: 8 }}>
              Add Synced Memory Note
            </Text>
            <View style={{ gap: 8 }}>
              <TextInput
                value={newMemTitle}
                onChangeText={setNewMemTitle}
                placeholder="Memory title (e.g., Passport Locker PIN)"
                placeholderTextColor={theme.inkMuted}
                style={[styles.input, { color: theme.inkPrimary, borderColor: theme.cardBorder }]}
              />
              <TextInput
                value={newMemContent}
                onChangeText={setNewMemContent}
                placeholder="Details synced across Mobile, Web & Telegram"
                placeholderTextColor={theme.inkMuted}
                style={[styles.input, { color: theme.inkPrimary, borderColor: theme.cardBorder }]}
              />
              <Pressable onPress={handleSaveCloudyMemory} disabled={busyKey === 'add_mem'} style={[styles.smallBtn, { backgroundColor: theme.primary, alignItems: 'center', paddingVertical: 11 }]}>
                {busyKey === 'add_mem' ? <SapticAvatarLoader config={avatarConfig} size={22} label="Syncing..." textColor="#FFF" /> : <Text style={styles.smallBtnTxt}>Save to Cloudy</Text>}
              </Pressable>
            </View>
          </LiquidGlassCard>
        </View>
      )}
    </ScrollView>
  );
};

const styles = StyleSheet.create({
  scroll: { padding: 16, paddingBottom: 118, gap: 12 },
  title: { fontWeight: '800', letterSpacing: -0.5 },
  segRow: { flexDirection: 'row', gap: 10 },
  segPill: { flex: 1, paddingVertical: 9, borderRadius: 99, borderWidth: 1, alignItems: 'center' },
  inputRow: { flexDirection: 'row', gap: 8, alignItems: 'center' },
  input: { borderWidth: 1, borderRadius: 12, paddingHorizontal: 12, paddingVertical: 10, fontSize: 13.5 },
  smallBtn: { paddingHorizontal: 14, paddingVertical: 10, borderRadius: 12 },
  smallBtnTxt: { color: '#FFF', fontWeight: '700', fontSize: 13 },
  listItemRow: { flexDirection: 'row', alignItems: 'center', gap: 10, paddingVertical: 6 },
  bubbleGrid: { flexDirection: 'row', flexWrap: 'wrap', gap: 10 },
  bubbleCard: { width: '48%', padding: 14, borderRadius: 20, borderWidth: 1.5 },
  nodeRow: { flexDirection: 'row', alignItems: 'center', gap: 8, paddingVertical: 7, borderBottomWidth: StyleSheet.hairlineWidth },
});
