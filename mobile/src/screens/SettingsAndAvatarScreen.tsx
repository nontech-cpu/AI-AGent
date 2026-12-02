import React, { useState } from 'react';
import { Pressable, ScrollView, StyleSheet, Switch, Text, TextInput, View } from 'react-native';
import * as Clipboard from 'expo-clipboard';
import * as WebBrowser from 'expo-web-browser';
import { Ionicons } from '@expo/vector-icons';
import { LiquidGlassCard } from '../components/LiquidGlass';
import { SapticAvatar3D, SapticAvatarLoader } from '../components/SapticAvatar3D';
import { AVATAR_EYE_COLORS, AVATAR_SKINS, ThemePalette } from '../theme/tokens';
import {
  AvatarActionMode,
  AvatarConfig,
  AvatarCostume,
  AvatarEyes,
  AvatarHat,
  AvatarSkin,
  SyncSnapshot,
  ThemeKey,
} from '../types/api';
import { getActiveApiBase, sapticApi } from '../services/api';

interface Props {
  theme: ThemePalette;
  snapshot: SyncSnapshot | null;
  chatId: number;
  avatarConfig: AvatarConfig;
  onUpdateLocalAvatar: (cfg: AvatarConfig) => void;
  onChangeTheme: (t: ThemeKey) => void;
  onToggleLargerText: (v: boolean) => void;
  onChanged: () => Promise<void>;
  onLogout: () => void;
  onNotify: (msg: string) => void;
}

const EYE_OPTIONS: AvatarEyes[] = ['classic', 'happy', 'visor', 'sparkle', 'wink', 'shades'];
const HAT_OPTIONS: AvatarHat[] = ['none', 'crown', 'cap', 'wizard', 'headset', 'halo', 'astronaut'];
const COSTUME_OPTIONS: AvatarCostume[] = ['none', 'coffee', 'cape', 'hoodie', 'jetpack', 'laptop'];
const ACTION_DEMOS: Array<{ key: AvatarActionMode; label: string }> = [
  { key: 'idle', label: 'Idle Bounce' },
  { key: 'thinking', label: '3D Spin' },
  { key: 'github_push', label: 'GitHub Push Packets' },
  { key: 'notion_sync', label: 'Notion Sync' },
  { key: 'celebrate', label: 'Celebrate' },
];

export const SettingsAndAvatarScreen: React.FC<Props> = ({
  theme,
  snapshot,
  chatId,
  avatarConfig,
  onUpdateLocalAvatar,
  onChangeTheme,
  onToggleLargerText,
  onChanged,
  onLogout,
  onNotify,
}) => {
  const [section, setSection] = useState<'studio' | 'settings' | 'feedback' | 'vault'>('studio');
  const [previewMode, setPreviewMode] = useState<AvatarActionMode>('idle');
  const [saving, setSaving] = useState(false);

  // Username claim state
  const [handleInput, setHandleInput] = useState(snapshot?.user_profile?.username || '');
  const [handleHint, setHandleHint] = useState<string | null>(null);

  // Preferences state
  const [sounds, setSounds] = useState(snapshot?.preferences?.sounds_enabled ?? true);
  const [largerText, setLargerText] = useState(snapshot?.preferences?.larger_text ?? false);
  const [lang, setLang] = useState(snapshot?.preferences?.reply_language || 'hinglish');

  // Feedback state
  const [fbCat, setFbCat] = useState('ui');
  const [fbRating, setFbRating] = useState(5);
  const [fbMsg, setFbMsg] = useState('');

  // Vault state
  const [challengeId, setChallengeId] = useState('');
  const [passInput, setPassInput] = useState('');
  const [devHintPass, setDevHintPass] = useState('');
  const [unlockedCode, setUnlockedCode] = useState<string | null>(null);
  const [wipeConfirmToken, setWipeConfirmToken] = useState<string | null>(null);

  const profile = snapshot?.user_profile;
  const integrations = snapshot?.integrations?.cards || [];

  const patchAvatar = async (patch: Partial<AvatarConfig>) => {
    const next = { ...avatarConfig, ...patch };
    onUpdateLocalAvatar(next);
    setSaving(true);
    try {
      await sapticApi.updateAvatar(patch);
      await onChanged();
    } catch (e: any) {
      onNotify(e?.message || 'Could not save avatar');
    } finally {
      setSaving(false);
    }
  };

  const handleCheckUsername = async () => {
    if (!handleInput.trim()) return;
    try {
      const r = await sapticApi.checkUsername(handleInput.trim());
      setHandleHint(r.message);
    } catch (e: any) {
      setHandleHint(e?.message || 'Invalid handle');
    }
  };

  const handleClaimUsername = async () => {
    if (!handleInput.trim()) return;
    setSaving(true);
    try {
      const r = await sapticApi.claimUsername(handleInput.trim());
      setHandleHint(r.message);
      await onChanged();
      onNotify(`Claimed @${r.username}`);
    } catch (e: any) {
      setHandleHint(e?.message || 'Handle unavailable');
    } finally {
      setSaving(false);
    }
  };

  const handleSavePrefs = async (nextLang: string, nextSounds: boolean, nextLarger: boolean, nextTheme: ThemeKey) => {
    setLang(nextLang);
    setSounds(nextSounds);
    setLargerText(nextLarger);
    onToggleLargerText(nextLarger);
    onChangeTheme(nextTheme);
    try {
      await sapticApi.updatePreferences({
        reply_language: nextLang,
        sounds_enabled: nextSounds,
        larger_text: nextLarger,
        theme: nextTheme,
      });
      await onChanged();
    } catch {}
  };

  const handleSubmitFeedback = async () => {
    if (fbMsg.trim().length < 2) return onNotify('Write a short message first');
    setSaving(true);
    try {
      await sapticApi.submitFeedback({ category: fbCat, rating: fbRating, message: fbMsg.trim() });
      setFbMsg('');
      onNotify('Thank you! Feedback saved to SapticAI cloud.');
    } catch (e: any) {
      onNotify(e?.message || 'Feedback failed');
    } finally {
      setSaving(false);
    }
  };

  const handleConnectCard = async (cardId: string) => {
    try {
      const base = getActiveApiBase();
      if (cardId === 'google_workspace' || cardId === 'google_calendar') {
        const res = await sapticApi.getGoogleConnectUrl(`${base}/app`);
        if (res.auth_url) await WebBrowser.openBrowserAsync(res.auth_url);
      } else if (cardId === 'notion' || cardId === 'github') {
        await WebBrowser.openBrowserAsync(
          `${base}/auth/${cardId}/start?chat_id=${encodeURIComponent(String(chatId))}&source=app&return_url=${encodeURIComponent(base + '/app')}`
        );
      }
      await onChanged();
    } catch (e: any) {
      onNotify(e?.message || 'Could not launch integration login');
    }
  };

  const handleVaultChallenge = async () => {
    setSaving(true);
    try {
      const ch = await sapticApi.securityChallenge();
      setChallengeId(ch.challenge_id);
      if (ch.dev_pass_code) setDevHintPass(ch.dev_pass_code);
      onNotify(`Verify pass sent via ${ch.delivered_via}`);
    } catch (e: any) {
      onNotify(e?.message || 'Challenge failed');
    } finally {
      setSaving(false);
    }
  };

  const handleVaultUnlock = async () => {
    try {
      const res = await sapticApi.securityUnlock(challengeId, passInput.trim());
      setUnlockedCode(res.security_code);
      onNotify('8-digit Vault unlocked');
    } catch (e: any) {
      onNotify(e?.message || 'Wrong verification pass');
    }
  };

  const handleWipeVerify = async () => {
    if (!unlockedCode) return;
    try {
      const res = await sapticApi.wipeVerifyCode(unlockedCode);
      setWipeConfirmToken(res.confirm_token);
    } catch (e: any) {
      onNotify(e?.message || 'Verification failed');
    }
  };

  const handleWipeExecute = async () => {
    if (!wipeConfirmToken) return;
    try {
      await sapticApi.wipeConfirm(wipeConfirmToken);
      setUnlockedCode(null);
      setWipeConfirmToken(null);
      await onChanged();
      onNotify('All account data permanently wiped');
    } catch (e: any) {
      onNotify(e?.message || 'Wipe failed');
    }
  };

  return (
    <ScrollView contentContainerStyle={styles.scroll} showsVerticalScrollIndicator={false}>
      {/* Top User Identity Banner */}
      <LiquidGlassCard theme={theme} highlight>
        <View style={styles.idRow}>
          <SapticAvatar3D
            config={avatarConfig}
            size={64}
            mode={saving ? 'thinking' : previewMode}
            showActionStage={previewMode !== 'idle'}
          />
          {previewMode === 'idle' && (
            <View style={{ flex: 1 }}>
              <Text style={{ color: theme.inkPrimary, fontSize: 17, fontWeight: '800' }}>
                @{profile?.username || `saptic_${chatId % 10000}`}
              </Text>
              <Text style={{ color: theme.primary, fontSize: 12, fontWeight: '700', marginTop: 2 }}>
                ID: {profile?.public_uid || `SAPTIC-${chatId % 10000}`}
              </Text>
              <Text style={{ color: theme.inkMuted, fontSize: 11.5, marginTop: 2 }}>
                Chat ID {chatId} · Telegram Synced Memory
              </Text>
            </View>
          )}
        </View>
      </LiquidGlassCard>

      {/* Sub-Navigation Pills */}
      <View style={styles.wrapRow}>
        {[
          { id: 'studio', label: '3D Avatar & ID' },
          { id: 'settings', label: 'Preferences & Apps' },
          { id: 'feedback', label: 'Send Feedback' },
          { id: 'vault', label: '8-Digit Vault' },
        ].map((item) => {
          const act = section === item.id;
          return (
            <Pressable
              key={item.id}
              onPress={() => setSection(item.id as any)}
              style={[
                styles.navPill,
                { backgroundColor: act ? theme.primary : theme.cardSurface, borderColor: act ? theme.primary : theme.cardBorder },
              ]}
            >
              <Text style={{ color: act ? '#FFF' : theme.inkMuted, fontWeight: '700', fontSize: 12.5 }}>{item.label}</Text>
            </Pressable>
          );
        })}
      </View>

      {section === 'studio' && (
        <View style={{ gap: 12 }}>
          {/* Animation Tester */}
          <LiquidGlassCard theme={theme}>
            <Text style={[styles.secTitle, { color: theme.inkPrimary }]}>3D Animation Stage Preview</Text>
            <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={styles.pillRow}>
              {ACTION_DEMOS.map((d) => (
                <Pressable
                  key={d.key}
                  onPress={() => setPreviewMode(d.key)}
                  style={[
                    styles.optChip,
                    { backgroundColor: previewMode === d.key ? theme.primary : 'transparent', borderColor: theme.cardBorder },
                  ]}
                >
                  <Text style={{ color: previewMode === d.key ? '#FFF' : theme.inkPrimary, fontSize: 12, fontWeight: '700' }}>{d.label}</Text>
                </Pressable>
              ))}
            </ScrollView>
          </LiquidGlassCard>

          {/* Unique Username Claim */}
          <LiquidGlassCard theme={theme}>
            <Text style={[styles.secTitle, { color: theme.inkPrimary }]}>Unique @Username Handle</Text>
            <View style={styles.rowGap}>
              <TextInput
                value={handleInput}
                onChangeText={setHandleInput}
                autoCapitalize="none"
                placeholder="e.g. neerav_ai"
                placeholderTextColor={theme.inkMuted}
                style={[styles.input, { flex: 1, color: theme.inkPrimary, borderColor: theme.cardBorder }]}
              />
              <Pressable onPress={handleCheckUsername} style={[styles.btnSm, { borderWidth: 1, borderColor: theme.cardBorder }]}>
                <Text style={{ color: theme.inkPrimary, fontWeight: '700', fontSize: 12 }}>Check</Text>
              </Pressable>
              <Pressable onPress={handleClaimUsername} style={[styles.btnSm, { backgroundColor: theme.primary }]}>
                <Text style={{ color: '#FFF', fontWeight: '700', fontSize: 12 }}>Claim</Text>
              </Pressable>
            </View>
            {handleHint ? <Text style={{ color: theme.primary, fontSize: 12, marginTop: 6 }}>{handleHint}</Text> : null}
          </LiquidGlassCard>

          {/* Color / Skin Selector */}
          <LiquidGlassCard theme={theme}>
            <Text style={[styles.secTitle, { color: theme.inkPrimary }]}>3D Sphere Color Skin</Text>
            <View style={styles.wrapRow}>
              {(Object.keys(AVATAR_SKINS) as AvatarSkin[]).map((sk) => {
                const skin = AVATAR_SKINS[sk];
                const act = (avatarConfig.preset_skin || 'saptic_classic') === sk;
                return (
                  <Pressable
                    key={sk}
                    onPress={() => patchAvatar({ preset_skin: sk, primary_color: skin.coreMid, aura_color: skin.aura })}
                    style={[
                      styles.optChip,
                      { borderColor: act ? skin.coreMid : theme.cardBorder, backgroundColor: act ? skin.coreMid + '22' : 'transparent' },
                    ]}
                  >
                    <View style={[styles.colorDot, { backgroundColor: skin.coreMid }]} />
                    <Text style={{ color: theme.inkPrimary, fontSize: 12, fontWeight: '700' }}>{skin.label}</Text>
                  </Pressable>
                );
              })}
            </View>
          </LiquidGlassCard>

          {/* Eyes Color & Style */}
          <LiquidGlassCard theme={theme}>
            <Text style={[styles.secTitle, { color: theme.inkPrimary }]}>Eye Glow Color</Text>
            <View style={styles.wrapRow}>
              {AVATAR_EYE_COLORS.map((ec) => {
                const act = (avatarConfig.eye_color || '#F8FAFC') === ec.key;
                return (
                  <Pressable
                    key={ec.key}
                    onPress={() => patchAvatar({ eye_color: ec.key })}
                    style={[
                      styles.optChip,
                      { borderColor: act ? ec.color : theme.cardBorder, backgroundColor: act ? ec.color + '25' : 'transparent' },
                    ]}
                  >
                    <View style={[styles.colorDot, { backgroundColor: ec.color, borderWidth: 1, borderColor: '#CBD5E1' }]} />
                    <Text style={{ color: theme.inkPrimary, fontSize: 12, fontWeight: '700' }}>{ec.label}</Text>
                  </Pressable>
                );
              })}
            </View>

            <Text style={[styles.secTitle, { color: theme.inkPrimary, marginTop: 14 }]}>Eyes Style</Text>
            <View style={styles.wrapRow}>
              {EYE_OPTIONS.map((ey) => (
                <Pressable
                  key={ey}
                  onPress={() => patchAvatar({ eye_style: ey })}
                  style={[styles.optChip, { backgroundColor: avatarConfig.eye_style === ey ? theme.primary : 'transparent', borderColor: theme.cardBorder }]}
                >
                  <Text style={{ color: avatarConfig.eye_style === ey ? '#FFF' : theme.inkPrimary, fontSize: 12, fontWeight: '700' }}>{ey}</Text>
                </Pressable>
              ))}
            </View>

            <Text style={[styles.secTitle, { color: theme.inkPrimary, marginTop: 14 }]}>Hats & Headgear</Text>
            <View style={styles.wrapRow}>
              {HAT_OPTIONS.map((ht) => (
                <Pressable
                  key={ht}
                  onPress={() => patchAvatar({ hat: ht })}
                  style={[styles.optChip, { backgroundColor: (avatarConfig.hat || 'none') === ht ? theme.primary : 'transparent', borderColor: theme.cardBorder }]}
                >
                  <Text style={{ color: (avatarConfig.hat || 'none') === ht ? '#FFF' : theme.inkPrimary, fontSize: 12, fontWeight: '700' }}>{ht}</Text>
                </Pressable>
              ))}
            </View>

            <Text style={[styles.secTitle, { color: theme.inkPrimary, marginTop: 14 }]}>Costumes & Gear</Text>
            <View style={styles.wrapRow}>
              {COSTUME_OPTIONS.map((cs) => (
                <Pressable
                  key={cs}
                  onPress={() => patchAvatar({ costume: cs })}
                  style={[styles.optChip, { backgroundColor: (avatarConfig.costume || 'none') === cs ? theme.primary : 'transparent', borderColor: theme.cardBorder }]}
                >
                  <Text style={{ color: (avatarConfig.costume || 'none') === cs ? '#FFF' : theme.inkPrimary, fontSize: 12, fontWeight: '700' }}>{cs}</Text>
                </Pressable>
              ))}
            </View>
          </LiquidGlassCard>
        </View>
      )}

      {section === 'settings' && (
        <View style={{ gap: 12 }}>
          <LiquidGlassCard theme={theme}>
            <Text style={[styles.secTitle, { color: theme.inkPrimary }]}>1-Command App Theme</Text>
            <View style={styles.wrapRow}>
              {(['azure', 'indigo', 'emerald', 'amber', 'obsidian'] as ThemeKey[]).map((tk) => (
                <Pressable
                  key={tk}
                  onPress={() => handleSavePrefs(lang, sounds, largerText, tk)}
                  style={[styles.optChip, { backgroundColor: theme.key === tk ? theme.primary : 'transparent', borderColor: theme.cardBorder }]}
                >
                  <Text style={{ color: theme.key === tk ? '#FFF' : theme.inkPrimary, fontSize: 12, fontWeight: '700' }}>{tk.toUpperCase()}</Text>
                </Pressable>
              ))}
            </View>

            <View style={styles.toggleRow}>
              <Text style={{ color: theme.inkPrimary, fontWeight: '700' }}>Sounds & Haptics</Text>
              <Switch value={sounds} onValueChange={(v) => handleSavePrefs(lang, v, largerText, theme.key)} />
            </View>
            <View style={styles.toggleRow}>
              <Text style={{ color: theme.inkPrimary, fontWeight: '700' }}>Larger Text (Accessibility)</Text>
              <Switch value={largerText} onValueChange={(v) => handleSavePrefs(lang, sounds, v, theme.key)} />
            </View>

            <Text style={[styles.secTitle, { color: theme.inkPrimary, marginTop: 10 }]}>Reply Language</Text>
            <View style={styles.wrapRow}>
              {['hinglish', 'english', 'hindi'].map((l) => (
                <Pressable
                  key={l}
                  onPress={() => handleSavePrefs(l, sounds, largerText, theme.key)}
                  style={[styles.optChip, { backgroundColor: lang === l ? theme.primary : 'transparent', borderColor: theme.cardBorder }]}
                >
                  <Text style={{ color: lang === l ? '#FFF' : theme.inkPrimary, fontSize: 12, fontWeight: '700' }}>{l}</Text>
                </Pressable>
              ))}
            </View>
          </LiquidGlassCard>

          <LiquidGlassCard theme={theme}>
            <View style={styles.toggleRow}>
              <Text style={[styles.secTitle, { color: theme.inkPrimary, marginBottom: 0 }]}>Connected Apps</Text>
              <Pressable onPress={async () => { await sapticApi.forceSyncAll(); await onChanged(); onNotify('All services synced'); }}>
                <Text style={{ color: theme.primary, fontWeight: '700', fontSize: 12.5 }}>Force Sync All</Text>
              </Pressable>
            </View>
            {integrations.map((card) => (
              <View key={card.id} style={[styles.intRow, { borderColor: theme.cardBorder }]}>
                <View style={{ flex: 1 }}>
                  <Text style={{ color: theme.inkPrimary, fontWeight: '700', fontSize: 14 }}>{card.name}</Text>
                  <Text style={{ color: theme.inkMuted, fontSize: 11.5 }}>{card.connected ? (card.account || 'Connected') : 'Not Connected'}</Text>
                </View>
                {card.connected ? (
                  card.id === 'google_workspace' || card.id === 'google_calendar' ? (
                    <Pressable onPress={async () => { await sapticApi.disconnectGoogle(); await onChanged(); }} style={[styles.btnSm, { borderWidth: 1, borderColor: theme.cardBorder }]}>
                      <Text style={{ color: theme.inkMuted, fontWeight: '700', fontSize: 12 }}>Disconnect</Text>
                    </Pressable>
                  ) : (
                    <Text style={{ color: '#10B981', fontWeight: '700', fontSize: 12 }}>Active ✓</Text>
                  )
                ) : (
                  <Pressable onPress={() => handleConnectCard(card.id)} style={[styles.btnSm, { backgroundColor: theme.primary }]}>
                    <Text style={{ color: '#FFF', fontWeight: '700', fontSize: 12 }}>Connect</Text>
                  </Pressable>
                )}
              </View>
            ))}
          </LiquidGlassCard>

          <Pressable onPress={onLogout} style={styles.logoutBtn}>
            <Ionicons name="log-out-outline" size={18} color="#DC2626" />
            <Text style={{ color: '#DC2626', fontWeight: '800', fontSize: 14 }}>Log out</Text>
          </Pressable>
        </View>
      )}

      {section === 'feedback' && (
        <LiquidGlassCard theme={theme}>
          <Text style={[styles.secTitle, { color: theme.inkPrimary }]}>Send Feedback to SapticAI</Text>
          <View style={styles.wrapRow}>
            {['ui', 'speed', 'memory', 'bug'].map((c) => (
              <Pressable
                key={c}
                onPress={() => setFbCat(c)}
                style={[styles.optChip, { backgroundColor: fbCat === c ? theme.primary : 'transparent', borderColor: theme.cardBorder }]}
              >
                <Text style={{ color: fbCat === c ? '#FFF' : theme.inkPrimary, fontSize: 12, fontWeight: '700' }}>{c.toUpperCase()}</Text>
              </Pressable>
            ))}
          </View>
          <View style={[styles.rowGap, { marginVertical: 10 }]}>
            {[1, 2, 3, 4, 5].map((star) => (
              <Pressable key={star} onPress={() => setFbRating(star)}>
                <Ionicons name={star <= fbRating ? 'star' : 'star-outline'} size={24} color="#F59E0B" />
              </Pressable>
            ))}
          </View>
          <TextInput
            value={fbMsg}
            onChangeText={setFbMsg}
            multiline
            numberOfLines={4}
            placeholder="Share suggestions or issues..."
            placeholderTextColor={theme.inkMuted}
            style={[styles.input, { minHeight: 90, textAlignVertical: 'top', color: theme.inkPrimary, borderColor: theme.cardBorder }]}
          />
          <Pressable onPress={handleSubmitFeedback} disabled={saving} style={[styles.primaryBtn, { backgroundColor: theme.primary, marginTop: 12 }]}>
            {saving ? <SapticAvatarLoader config={avatarConfig} size={22} label="Sending..." textColor="#FFF" /> : <Text style={{ color: '#FFF', fontWeight: '700' }}>Submit Feedback</Text>}
          </Pressable>
        </LiquidGlassCard>
      )}

      {section === 'vault' && (
        <LiquidGlassCard theme={theme}>
          <Text style={[styles.secTitle, { color: theme.inkPrimary }]}>8-Digit App Security Vault</Text>
          <Text style={{ color: theme.inkMuted, fontSize: 12.5, marginBottom: 10 }}>
            Reveal & copy your 8-digit security code for sensitive wipe confirmations.
          </Text>
          {!unlockedCode ? (
            <View style={{ gap: 10 }}>
              <Pressable onPress={handleVaultChallenge} style={[styles.primaryBtn, { backgroundColor: theme.primary }]}>
                <Text style={{ color: '#FFF', fontWeight: '700' }}>Request 1-Time Unlock Pass</Text>
              </Pressable>
              {challengeId ? (
                <View style={{ gap: 8 }}>
                  {devHintPass ? <Text style={{ color: theme.primary, fontSize: 12 }}>Verification Pass: {devHintPass}</Text> : null}
                  <View style={styles.rowGap}>
                    <TextInput
                      value={passInput}
                      onChangeText={setPassInput}
                      placeholder="Enter pass..."
                      placeholderTextColor={theme.inkMuted}
                      style={[styles.input, { flex: 1, color: theme.inkPrimary, borderColor: theme.cardBorder }]}
                    />
                    <Pressable onPress={handleVaultUnlock} style={[styles.btnSm, { backgroundColor: theme.primary }]}>
                      <Text style={{ color: '#FFF', fontWeight: '700' }}>Unlock</Text>
                    </Pressable>
                  </View>
                </View>
              ) : null}
            </View>
          ) : (
            <View style={{ gap: 10 }}>
              <View style={[styles.codeReveal, { backgroundColor: theme.badgeBg }]}>
                <Text style={{ fontSize: 22, fontWeight: '800', color: theme.primary, letterSpacing: 3 }}>{unlockedCode}</Text>
                <Pressable onPress={async () => { await Clipboard.setStringAsync(unlockedCode); onNotify('8-digit code copied!'); }}>
                  <Text style={{ color: theme.primary, fontWeight: '700', marginTop: 4 }}>Tap to Copy</Text>
                </Pressable>
              </View>
              {!wipeConfirmToken ? (
                <Pressable onPress={handleWipeVerify} style={[styles.logoutBtn, { borderColor: '#FCA5A5', borderWidth: 1 }]}>
                  <Text style={{ color: '#DC2626', fontWeight: '800' }}>Request Data Wipe (Step 1)</Text>
                </Pressable>
              ) : (
                <Pressable onPress={handleWipeExecute} style={[styles.primaryBtn, { backgroundColor: '#DC2626' }]}>
                  <Text style={{ color: '#FFF', fontWeight: '800' }}>CONFIRM PERMANENT WIPE</Text>
                </Pressable>
              )}
            </View>
          )}
        </LiquidGlassCard>
      )}
    </ScrollView>
  );
};

const styles = StyleSheet.create({
  scroll: { padding: 16, paddingBottom: 118, gap: 12 },
  idRow: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  pillRow: { flexDirection: 'row', gap: 8, paddingVertical: 4 },
  navPill: { paddingHorizontal: 14, paddingVertical: 8, borderRadius: 99, borderWidth: 1 },
  secTitle: { fontSize: 15, fontWeight: '800', marginBottom: 8 },
  rowGap: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  wrapRow: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  optChip: { flexDirection: 'row', alignItems: 'center', gap: 6, paddingHorizontal: 11, paddingVertical: 7, borderRadius: 99, borderWidth: 1 },
  colorDot: { width: 12, height: 12, borderRadius: 6 },
  input: { borderWidth: 1, borderRadius: 12, paddingHorizontal: 12, paddingVertical: 10, fontSize: 13.5 },
  btnSm: { paddingHorizontal: 13, paddingVertical: 10, borderRadius: 12 },
  primaryBtn: { paddingVertical: 13, borderRadius: 14, alignItems: 'center' },
  toggleRow: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', paddingVertical: 8 },
  intRow: { flexDirection: 'row', alignItems: 'center', gap: 10, paddingVertical: 10, borderBottomWidth: StyleSheet.hairlineWidth },
  logoutBtn: { paddingVertical: 13, borderRadius: 14, alignItems: 'center', flexDirection: 'row', justifyContent: 'center', gap: 8, backgroundColor: 'rgba(220,38,38,0.08)' },
  codeReveal: { padding: 14, borderRadius: 14, alignItems: 'center' },
});
