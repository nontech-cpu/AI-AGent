import React, { useRef, useState } from 'react';
import {
  KeyboardAvoidingView,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from 'react-native';
import { LinearGradient } from 'expo-linear-gradient';
import { Ionicons } from '@expo/vector-icons';
import { SapticAvatar3D, SapticAvatarLoader } from '../components/SapticAvatar3D';
import { LiquidGlassCard } from '../components/LiquidGlass';
import { ThemePalette } from '../theme/tokens';
import { AvatarActionMode, AvatarConfig, ChatMessage } from '../types/api';

interface Props {
  theme: ThemePalette;
  messages: ChatMessage[];
  avatarConfig?: AvatarConfig;
  inFlight: boolean;
  onSend: (text: string) => Promise<void>;
  onResetLocal?: () => void;
}

function inferLiveStageMode(text: string): AvatarActionMode {
  const low = text.toLowerCase();
  if (low.includes('github') || low.includes('push') || low.includes('commit') || low.includes('repo')) {
    return 'github_push';
  }
  if (low.includes('notion')) return 'notion_sync';
  if (low.includes('calendar') || low.includes('meeting') || low.includes('email')) return 'calendar_sync';
  if (low.includes('remember') || low.includes('memory') || low.includes('cloudy') || low.includes('note')) {
    return 'memory_save';
  }
  return 'thinking';
}

export const ChatScreen: React.FC<Props> = ({
  theme,
  messages,
  avatarConfig,
  inFlight,
  onSend,
}) => {
  const [input, setInput] = useState('');
  const [activeStageMode, setActiveStageMode] = useState<AvatarActionMode>('idle');
  const scrollRef = useRef<any>(null);

  const lastAi = [...messages].reverse().find((m) => m.role === 'ai' && !m.pendingTyping);
  const stageMode: AvatarActionMode = inFlight
    ? activeStageMode
    : lastAi?.animationHint || 'idle';

  const handleSend = async (overrideText?: string) => {
    if (inFlight) return;
    const msg = (overrideText ?? input).trim();
    if (!msg) return;
    if (!overrideText) setInput('');
    const nextMode = inferLiveStageMode(msg);
    setActiveStageMode(nextMode);
    setTimeout(() => scrollRef.current?.scrollToEnd({ animated: true }), 60);
    await onSend(msg);
    setTimeout(() => scrollRef.current?.scrollToEnd({ animated: true }), 80);
  };

  return (
    <KeyboardAvoidingView
      style={styles.flex}
      behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      keyboardVerticalOffset={80}
    >
      {/* Top Channel Isolation & Live 3D Companion Action Stage */}
      <View style={styles.stageWrap}>
        <LiquidGlassCard theme={theme} style={{ borderRadius: 20 }}>
          <View style={styles.stageRow}>
            <SapticAvatar3D
              config={avatarConfig}
              size={58}
              mode={stageMode}
              showActionStage={stageMode !== 'idle'}
            />
            {stageMode === 'idle' && (
              <View style={{ flex: 1 }}>
                <View style={styles.isoPillRow}>
                  <View style={[styles.isoBadge, { backgroundColor: theme.badgeBg }]}>
                    <Ionicons name="lock-closed" size={11} color={theme.badgeText} />
                    <Text style={[styles.isoTxt, { color: theme.badgeText }]}>Private App Chat</Text>
                  </View>
                  <View style={[styles.isoBadge, { backgroundColor: theme.badgeBg }]}>
                    <Ionicons name="cloud-done" size={11} color={theme.accent} />
                    <Text style={[styles.isoTxt, { color: theme.inkMuted }]}>Memory Synced</Text>
                  </View>
                </View>
                <Text style={{ fontSize: 11.5, color: theme.inkMuted, marginTop: 4 }}>
                  Telegram chats stay hidden here; memory & schedule stay 100% synced.
                </Text>
              </View>
            )}
          </View>
        </LiquidGlassCard>
      </View>

      {/* Chat Stream */}
      <ScrollView
        ref={scrollRef}
        style={styles.flex}
        contentContainerStyle={styles.chatScroll}
        onContentSizeChange={() => scrollRef.current?.scrollToEnd({ animated: true })}
      >
        {messages.length === 0 ? (
          <View style={[styles.aiBubble, { backgroundColor: theme.aiBubble, borderColor: theme.cardBorder }]}>
            <Text style={[styles.aiHead, { color: theme.primary }]}>SAPTIC AI</Text>
            <Text style={[styles.msgTxt, { color: theme.inkPrimary, fontSize: 14 * theme.scale }]}>
              Namaste! Yeh aapki private app chat hai — Telegram messages yahan mix nahi honge, lekin aapke reminders, tasks, calendar aur Cloudy memory 100% synced hain.
            </Text>
          </View>
        ) : (
          messages.map((m) => {
            if (m.role === 'user') {
              return (
                <LinearGradient key={m.id} colors={theme.userBubble} style={styles.userBubble}>
                  <Text style={[styles.userTxt, { fontSize: 14 * theme.scale }]}>{m.text}</Text>
                </LinearGradient>
              );
            }
            if (m.pendingTyping) {
              return (
                <View key={m.id} style={[styles.aiBubble, { backgroundColor: theme.aiBubble, borderColor: theme.cardBorder }]}>
                  <Text style={[styles.aiHead, { color: theme.primary }]}>SAPTIC AI</Text>
                  <SapticAvatarLoader
                    config={avatarConfig}
                    size={32}
                    mode={activeStageMode}
                    label={m.text || 'Thinking & syncing live state...'}
                    textColor={theme.primary}
                  />
                </View>
              );
            }
            return (
              <View key={m.id} style={[styles.aiBubble, { backgroundColor: theme.aiBubble, borderColor: theme.cardBorder }]}>
                <Text style={[styles.aiHead, { color: theme.primary }]}>SAPTIC AI</Text>
                <Text style={[styles.msgTxt, { color: theme.inkPrimary, fontSize: 14 * theme.scale }]}>{m.text}</Text>
                {m.pendingAction?.kind === 'app_wipe_awaiting_confirm' && (
                  <View style={styles.confirmRow}>
                    <Pressable onPress={() => handleSend('CONFIRM DELETE')} style={styles.dangerBtn}>
                      <Text style={styles.dangerTxt}>CONFIRM DELETE</Text>
                    </Pressable>
                    <Pressable onPress={() => handleSend('cancel')} style={[styles.cancelBtn, { borderColor: theme.cardBorder }]}>
                      <Text style={{ color: theme.inkPrimary, fontWeight: '700', fontSize: 12 }}>Cancel</Text>
                    </Pressable>
                  </View>
                )}
              </View>
            );
          })
        )}
      </ScrollView>

      {/* Quick Chips + Composer */}
      <View style={styles.composerContainer}>
        <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={styles.chipsRow}>
          {[
            'Summarize my schedule today',
            'Remind me at 6 PM to call Marcus',
            'Push status to GitHub',
            'Are Google and Notion connected?',
          ].map((q) => (
            <Pressable
              key={q}
              onPress={() => handleSend(q)}
              style={[styles.chip, { backgroundColor: theme.cardSurface, borderColor: theme.cardBorder }]}
            >
              <Text style={{ color: theme.inkPrimary, fontSize: 12, fontWeight: '600' }}>{q}</Text>
            </Pressable>
          ))}
        </ScrollView>

        <View style={[styles.composerBar, { backgroundColor: theme.cardSurface, borderColor: theme.cardBorder }]}>
          <TextInput
            value={input}
            onChangeText={setInput}
            placeholder="Ask SapticAI or run GitHub / Calendar..."
            placeholderTextColor={theme.inkMuted}
            onSubmitEditing={() => handleSend()}
            returnKeyType="send"
            style={[styles.input, { color: theme.inkPrimary }]}
          />
          <Pressable
            onPress={() => handleSend()}
            disabled={inFlight}
            style={[styles.sendBtn, { backgroundColor: theme.primary }]}
          >
            {inFlight ? (
              <SapticAvatarLoader config={avatarConfig} size={24} mode={activeStageMode} />
            ) : (
              <Ionicons name="send" size={16} color="#FFF" />
            )}
          </Pressable>
        </View>
      </View>
    </KeyboardAvoidingView>
  );
};

const styles = StyleSheet.create({
  flex: { flex: 1 },
  stageWrap: { paddingHorizontal: 14, paddingTop: 6 },
  stageRow: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  isoPillRow: { flexDirection: 'row', gap: 6, flexWrap: 'wrap' },
  isoBadge: { flexDirection: 'row', alignItems: 'center', gap: 4, paddingHorizontal: 8, paddingVertical: 4, borderRadius: 99 },
  isoTxt: { fontSize: 11, fontWeight: '700' },
  chatScroll: { padding: 14, gap: 10, paddingBottom: 16 },
  userBubble: {
    alignSelf: 'flex-end',
    maxWidth: '82%',
    paddingHorizontal: 14,
    paddingVertical: 10,
    borderRadius: 18,
    borderBottomRightRadius: 4,
  },
  userTxt: { color: '#FFFFFF', fontWeight: '600', lineHeight: 20 },
  aiBubble: {
    alignSelf: 'flex-start',
    maxWidth: '88%',
    paddingHorizontal: 14,
    paddingVertical: 11,
    borderRadius: 18,
    borderBottomLeftRadius: 4,
    borderWidth: 1,
    gap: 4,
  },
  aiHead: { fontSize: 10.5, fontWeight: '800', letterSpacing: 0.7 },
  msgTxt: { lineHeight: 20 },
  confirmRow: { flexDirection: 'row', gap: 8, marginTop: 8 },
  dangerBtn: { backgroundColor: '#DC2626', paddingHorizontal: 12, paddingVertical: 8, borderRadius: 10 },
  dangerTxt: { color: '#FFF', fontWeight: '800', fontSize: 12 },
  cancelBtn: { borderWidth: 1, paddingHorizontal: 12, paddingVertical: 8, borderRadius: 10 },
  composerContainer: { paddingHorizontal: 14, paddingBottom: 92, gap: 8 },
  chipsRow: { gap: 8 },
  chip: { paddingHorizontal: 12, paddingVertical: 7, borderRadius: 99, borderWidth: 1 },
  composerBar: {
    flexDirection: 'row',
    alignItems: 'center',
    borderWidth: 1,
    borderRadius: 26,
    paddingLeft: 16,
    paddingRight: 6,
    paddingVertical: 5,
    gap: 8,
  },
  input: { flex: 1, fontSize: 14.5, paddingVertical: 6 },
  sendBtn: { width: 40, height: 40, borderRadius: 20, alignItems: 'center', justifyContent: 'center' },
});
