import React, { useState } from 'react';
import {
  KeyboardAvoidingView,
  Linking,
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
import { getActiveApiBase, sapticApi, setApiContext } from '../services/api';
import { getOrCreateDeviceId, STORAGE_KEYS, setSecureItem } from '../services/storage';

interface Props {
  theme: ThemePalette;
  onAuthenticated: (auth: {
    token: string;
    chatId: number;
    securityCode?: string;
    publicUid?: string;
    username?: string;
  }) => void;
}

export const LoginScreen: React.FC<Props> = ({ theme, onAuthenticated }) => {
  const [phone, setPhone] = useState('+91');
  const [step, setStep] = useState<'phone' | 'otp'>('phone');
  const [verificationId, setVerificationId] = useState('');
  const [otpInput, setOtpInput] = useState('');
  const [botUrl, setBotUrl] = useState('');
  const [loading, setLoading] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [showServerCfg, setShowServerCfg] = useState(false);
  const [serverUrl, setServerUrl] = useState(getActiveApiBase());

  const applyServerUrl = async () => {
    const clean = serverUrl.trim().replace(/\/+$/, '');
    setApiContext({ apiBase: clean });
    await setSecureItem(STORAGE_KEYS.API_BASE, clean);
    setStatusMsg(`Backend set to ${clean}`);
    setErrorMsg(null);
  };

  const handleStartVerification = async () => {
    const cleanPhone = phone.trim();
    if (cleanPhone.replace(/\D/g, '').length < 10) {
      setErrorMsg('Enter a valid 10+ digit phone number with country code.');
      return;
    }
    setErrorMsg(null);
    setStatusMsg(null);
    setLoading(true);
    try {
      if (serverUrl.trim()) {
        setApiContext({ apiBase: serverUrl.trim() });
      }
      const deviceId = await getOrCreateDeviceId();
      const res = await sapticApi.startTelegramVerification(cleanPhone, deviceId);
      setVerificationId(res.verification_id);
      setBotUrl(res.telegram_url);
      setOtpInput('');
      setStep('otp');
      setStatusMsg('Tap "Open Telegram Bot" below, press Start in Telegram to get your 6-digit OTP, then enter it here.');
      if (res.telegram_url) {
        Linking.openURL(res.telegram_url).catch(() => {});
      }
    } catch (err: any) {
      setErrorMsg(err?.message || 'Unable to start Telegram verification.');
    } finally {
      setLoading(false);
    }
  };

  const handleVerifyOtp = async () => {
    const cleanOtp = otpInput.trim();
    if (!/^\d{6}$/.test(cleanOtp)) {
      setErrorMsg('Enter the exact 6-digit OTP received in your Telegram bot chat.');
      return;
    }
    setErrorMsg(null);
    setLoading(true);
    try {
      const deviceId = await getOrCreateDeviceId();
      const ver = await sapticApi.verifyTelegramOtp(verificationId, cleanOtp, deviceId);
      if (!ver.verified || !ver.chat_id) {
        throw new Error('Verification failed. Please check the 6-digit OTP.');
      }
      const sess = await sapticApi.createSession({
        verification_id: verificationId,
        chat_id: ver.chat_id,
      });
      await setSecureItem(STORAGE_KEYS.TOKEN, sess.token);
      await setSecureItem(STORAGE_KEYS.CHAT_ID, String(sess.chat_id));
      if (sess.security_code || ver.security_code) {
        await setSecureItem(STORAGE_KEYS.SECURITY_CODE, sess.security_code || ver.security_code || '');
      }
      if (sess.public_uid) await setSecureItem(STORAGE_KEYS.PUBLIC_UID, sess.public_uid);
      if (sess.username) await setSecureItem(STORAGE_KEYS.USERNAME, sess.username);
      setApiContext({ token: sess.token, chatId: sess.chat_id });
      onAuthenticated({
        token: sess.token,
        chatId: sess.chat_id,
        securityCode: sess.security_code || ver.security_code,
        publicUid: sess.public_uid,
        username: sess.username,
      });
    } catch (err: any) {
      setErrorMsg(err?.message || 'Invalid OTP or verification expired.');
    } finally {
      setLoading(false);
    }
  };

  return (
    <LinearGradient colors={theme.bgGradient} style={styles.flex}>
      <KeyboardAvoidingView behavior={Platform.OS === 'ios' ? 'padding' : undefined} style={styles.flex}>
        <ScrollView contentContainerStyle={styles.scroll} keyboardShouldPersistTaps="handled">
          <View style={styles.heroWrap}>
            <SapticAvatar3D size={118} mode={loading ? 'thinking' : 'idle'} />
            <Text style={[styles.brandTitle, { color: theme.inkPrimary }]}>SapticAI</Text>
            <Text style={[styles.brandSub, { color: theme.inkMuted }]}>
              Private Mobile Companion · Synced Memory, Tasks & Cloudy Vault
            </Text>
          </View>

          <LiquidGlassCard theme={theme} highlight>
            <View style={styles.badgeRow}>
              <View style={[styles.pillBadge, { backgroundColor: theme.badgeBg }]}>
                <Text style={[styles.pillBadgeTxt, { color: theme.badgeText }]}>
                  {step === 'phone' ? 'STEP 1 · TELEGRAM AUTH' : 'STEP 2 · ENTER 6-DIGIT OTP'}
                </Text>
              </View>
              <Pressable onPress={() => setShowServerCfg((v) => !v)} hitSlop={8}>
                <Ionicons name="server-outline" size={18} color={theme.inkMuted} />
              </Pressable>
            </View>

            {showServerCfg && (
              <View style={styles.serverBox}>
                <Text style={[styles.fieldLabel, { color: theme.inkMuted }]}>Backend Server URL</Text>
                <View style={styles.serverRow}>
                  <TextInput
                    value={serverUrl}
                    onChangeText={setServerUrl}
                    placeholder="http://192.168.1.13:8000"
                    placeholderTextColor={theme.inkMuted}
                    autoCapitalize="none"
                    style={[styles.input, styles.flex, { color: theme.inkPrimary, borderColor: theme.cardBorder }]}
                  />
                  <Pressable onPress={applyServerUrl} style={[styles.miniBtn, { backgroundColor: theme.primary }]}>
                    <Text style={styles.miniBtnTxt}>Save</Text>
                  </Pressable>
                </View>
              </View>
            )}

            {step === 'phone' ? (
              <View style={{ gap: 14 }}>
                <Text style={[styles.cardTitle, { color: theme.inkPrimary }]}>
                  Sign in with Telegram
                </Text>
                <Text style={[styles.cardDesc, { color: theme.inkMuted }]}>
                  Your Reminders, Tasks, Lists, Calendar & Cloudy memory sync instantly while your App chat stays 100% private from Telegram chat history.
                </Text>

                <Text style={[styles.fieldLabel, { color: theme.inkMuted }]}>Phone Number</Text>
                <TextInput
                  value={phone}
                  onChangeText={setPhone}
                  keyboardType="phone-pad"
                  placeholder="+91 9876543210"
                  placeholderTextColor={theme.inkMuted}
                  style={[styles.input, { color: theme.inkPrimary, borderColor: theme.cardBorder }]}
                />

                {loading ? (
                  <View style={styles.loaderBox}>
                    <SapticAvatarLoader size={42} label="Connecting to Telegram OTP bot..." textColor={theme.primary} />
                  </View>
                ) : (
                  <Pressable
                    onPress={handleStartVerification}
                    style={[styles.primaryBtn, { backgroundColor: theme.primary }]}
                  >
                    <Ionicons name="paper-plane" size={16} color="#FFF" />
                    <Text style={styles.primaryBtnTxt}>Continue with Telegram</Text>
                  </Pressable>
                )}
              </View>
            ) : (
              <View style={{ gap: 14 }}>
                <Text style={[styles.cardTitle, { color: theme.inkPrimary }]}>
                  Enter 6-Digit OTP
                </Text>

                {botUrl ? (
                  <Pressable
                    onPress={() => Linking.openURL(botUrl)}
                    style={[styles.botBtn, { backgroundColor: theme.badgeBg, borderColor: theme.primary + '55' }]}
                  >
                    <Ionicons name="paper-plane-outline" size={16} color={theme.primary} />
                    <Text style={[styles.botBtnTxt, { color: theme.primary }]}>Open Telegram Bot for OTP ↗</Text>
                  </Pressable>
                ) : null}

                <Text style={[styles.fieldLabel, { color: theme.inkMuted }]}>6-Digit Code from Telegram</Text>
                <TextInput
                  value={otpInput}
                  onChangeText={setOtpInput}
                  keyboardType="number-pad"
                  maxLength={6}
                  placeholder="123456"
                  placeholderTextColor={theme.inkMuted}
                  style={[styles.otpInput, { color: theme.inkPrimary, borderColor: theme.cardBorder }]}
                />

                {loading ? (
                  <View style={styles.loaderBox}>
                    <SapticAvatarLoader size={42} label="Verifying OTP & unlocking vault..." textColor={theme.primary} />
                  </View>
                ) : (
                  <View style={styles.rowGap}>
                    <Pressable
                      onPress={handleVerifyOtp}
                      style={[styles.primaryBtn, styles.flex, { backgroundColor: theme.primary }]}
                    >
                      <Text style={styles.primaryBtnTxt}>Verify & Enter App</Text>
                    </Pressable>
                    <Pressable
                      onPress={() => setStep('phone')}
                      style={[styles.secondaryBtn, { borderColor: theme.cardBorder, paddingHorizontal: 14 }]}
                    >
                      <Text style={[styles.secondaryBtnTxt, { color: theme.inkMuted }]}>Back</Text>
                    </Pressable>
                  </View>
                )}
              </View>
            )}

            {statusMsg ? <Text style={[styles.statusTxt, { color: theme.primary }]}>{statusMsg}</Text> : null}
            {errorMsg ? <Text style={styles.errorTxt}>⚠ {errorMsg}</Text> : null}
          </LiquidGlassCard>

          <Text style={[styles.footerNote, { color: theme.inkMuted }]}>
            Encrypted 8-digit Vault Key + Unique @username assigned on login
          </Text>
        </ScrollView>
      </KeyboardAvoidingView>
    </LinearGradient>
  );
};

const styles = StyleSheet.create({
  flex: { flex: 1 },
  scroll: { padding: 20, paddingTop: 52, paddingBottom: 40, gap: 18 },
  heroWrap: { alignItems: 'center', marginBottom: 4 },
  brandTitle: { fontSize: 30, fontWeight: '800', marginTop: 6, letterSpacing: -0.6 },
  brandSub: { fontSize: 13, textAlign: 'center', marginTop: 4, maxWidth: 300, lineHeight: 19 },
  badgeRow: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 },
  pillBadge: { paddingHorizontal: 10, paddingVertical: 5, borderRadius: 99 },
  pillBadgeTxt: { fontSize: 11, fontWeight: '800', letterSpacing: 0.6 },
  cardTitle: { fontSize: 20, fontWeight: '800' },
  cardDesc: { fontSize: 13, lineHeight: 19 },
  fieldLabel: { fontSize: 12, fontWeight: '700', textTransform: 'uppercase', letterSpacing: 0.5 },
  input: {
    borderWidth: 1,
    borderRadius: 14,
    paddingHorizontal: 14,
    paddingVertical: 12,
    fontSize: 15,
    fontWeight: '600',
    backgroundColor: 'rgba(255,255,255,0.45)',
  },
  otpInput: {
    borderWidth: 1.5,
    borderRadius: 16,
    paddingHorizontal: 16,
    paddingVertical: 13,
    fontSize: 24,
    fontWeight: '800',
    letterSpacing: 8,
    textAlign: 'center',
    backgroundColor: 'rgba(255,255,255,0.55)',
  },
  botBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 8,
    paddingVertical: 12,
    borderRadius: 14,
    borderWidth: 1,
  },
  botBtnTxt: { fontSize: 14, fontWeight: '800' },
  primaryBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 8,
    paddingVertical: 14,
    borderRadius: 16,
  },
  primaryBtnTxt: { color: '#FFFFFF', fontSize: 15, fontWeight: '700' },
  secondaryBtn: {
    alignItems: 'center',
    justifyContent: 'center',
    borderWidth: 1,
    paddingVertical: 12,
    borderRadius: 14,
  },
  secondaryBtnTxt: { fontSize: 13.5, fontWeight: '700' },
  rowGap: { flexDirection: 'row', gap: 10 },
  loaderBox: { paddingVertical: 8, alignItems: 'center' },
  serverBox: { marginBottom: 12, gap: 6 },
  serverRow: { flexDirection: 'row', gap: 8, alignItems: 'center' },
  miniBtn: { paddingHorizontal: 14, paddingVertical: 12, borderRadius: 12 },
  miniBtnTxt: { color: '#FFF', fontWeight: '700', fontSize: 13 },
  statusTxt: { marginTop: 12, fontSize: 12.5, fontWeight: '600', lineHeight: 18 },
  errorTxt: { marginTop: 10, fontSize: 12.5, fontWeight: '700', color: '#DC2626' },
  footerNote: { fontSize: 11.5, textAlign: 'center', marginTop: 4 },
});
