import { AvatarSkin, ThemeKey } from '../types/api';

export interface ThemePalette {
  key: ThemeKey;
  label: string;
  isDark: boolean;
  primary: string;
  deep: string;
  accent: string;
  aura: string;
  bgGradient: [string, string, string];
  cardSurface: string;
  cardBorder: string;
  glassBarBg: string;
  glassBarBorder: string;
  inkPrimary: string;
  inkMuted: string;
  userBubble: [string, string];
  aiBubble: string;
  badgeBg: string;
  badgeText: string;
  scale: number;
}

const THEMES: Record<ThemeKey, Omit<ThemePalette, 'scale'>> = {
  azure: {
    key: 'azure',
    label: 'Saptic Azure',
    isDark: false,
    primary: '#2B6CE6',
    deep: '#1D4ED8',
    accent: '#6366F1',
    aura: '#60A5FA',
    bgGradient: ['#EAF2FF', '#F5F8FF', '#F8FAFC'],
    cardSurface: 'rgba(255, 255, 255, 0.84)',
    cardBorder: 'rgba(148, 163, 184, 0.24)',
    glassBarBg: 'rgba(255, 255, 255, 0.78)',
    glassBarBorder: 'rgba(255, 255, 255, 0.92)',
    inkPrimary: '#0F172A',
    inkMuted: '#475569',
    userBubble: ['#3B82F6', '#2563EB'],
    aiBubble: 'rgba(255, 255, 255, 0.92)',
    badgeBg: 'rgba(43, 108, 230, 0.12)',
    badgeText: '#1D4ED8',
  },
  indigo: {
    key: 'indigo',
    label: 'Cosmic Indigo',
    isDark: false,
    primary: '#5B4CE6',
    deep: '#4338CA',
    accent: '#8B5CF6',
    aura: '#A78BFA',
    bgGradient: ['#EDE9FE', '#F5F3FF', '#F8FAFC'],
    cardSurface: 'rgba(255, 255, 255, 0.85)',
    cardBorder: 'rgba(139, 92, 246, 0.22)',
    glassBarBg: 'rgba(255, 255, 255, 0.80)',
    glassBarBorder: 'rgba(255, 255, 255, 0.95)',
    inkPrimary: '#1E1B4B',
    inkMuted: '#4C1D95',
    userBubble: ['#6366F1', '#4F46E5'],
    aiBubble: 'rgba(255, 255, 255, 0.92)',
    badgeBg: 'rgba(91, 76, 230, 0.12)',
    badgeText: '#4338CA',
  },
  emerald: {
    key: 'emerald',
    label: 'Mint Aura',
    isDark: false,
    primary: '#059669',
    deep: '#047857',
    accent: '#0D9488',
    aura: '#34D399',
    bgGradient: ['#D1FAE5', '#ECFDF5', '#F8FAFC'],
    cardSurface: 'rgba(255, 255, 255, 0.86)',
    cardBorder: 'rgba(16, 185, 129, 0.22)',
    glassBarBg: 'rgba(255, 255, 255, 0.80)',
    glassBarBorder: 'rgba(255, 255, 255, 0.95)',
    inkPrimary: '#064E3B',
    inkMuted: '#047857',
    userBubble: ['#10B981', '#059669'],
    aiBubble: 'rgba(255, 255, 255, 0.94)',
    badgeBg: 'rgba(5, 150, 105, 0.12)',
    badgeText: '#047857',
  },
  amber: {
    key: 'amber',
    label: 'Solar Silk',
    isDark: false,
    primary: '#D97706',
    deep: '#B45309',
    accent: '#F59E0B',
    aura: '#FBBF24',
    bgGradient: ['#FEF3C7', '#FFFBEB', '#FAF8F5'],
    cardSurface: 'rgba(255, 255, 255, 0.86)',
    cardBorder: 'rgba(245, 158, 11, 0.24)',
    glassBarBg: 'rgba(255, 255, 255, 0.82)',
    glassBarBorder: 'rgba(255, 255, 255, 0.96)',
    inkPrimary: '#451A03',
    inkMuted: '#92400E',
    userBubble: ['#F59E0B', '#D97706'],
    aiBubble: 'rgba(255, 255, 255, 0.94)',
    badgeBg: 'rgba(217, 119, 6, 0.12)',
    badgeText: '#B45309',
  },
  obsidian: {
    key: 'obsidian',
    label: 'Midnight Glass',
    isDark: true,
    primary: '#60A5FA',
    deep: '#3B82F6',
    accent: '#A78BFA',
    aura: '#38BDF8',
    bgGradient: ['#0B1120', '#111827', '#1E293B'],
    cardSurface: 'rgba(30, 41, 59, 0.78)',
    cardBorder: 'rgba(148, 163, 184, 0.20)',
    glassBarBg: 'rgba(15, 23, 42, 0.84)',
    glassBarBorder: 'rgba(148, 163, 184, 0.26)',
    inkPrimary: '#F8FAFC',
    inkMuted: '#94A3B8',
    userBubble: ['#3B82F6', '#2563EB'],
    aiBubble: 'rgba(30, 41, 59, 0.92)',
    badgeBg: 'rgba(96, 165, 250, 0.18)',
    badgeText: '#93C5FD',
  },
};

export const AVATAR_SKINS: Record<
  AvatarSkin,
  { label: string; coreLight: string; coreMid: string; coreDeep: string; rim: string; aura: string; eyeGlow: string }
> = {
  saptic_classic: {
    label: 'Saptic Chrome',
    coreLight: '#F8FAFC',
    coreMid: '#94A3B8',
    coreDeep: '#1E293B',
    rim: '#E2E8F0',
    aura: '#94A3B8',
    eyeGlow: '#F8FAFC',
  },
  azure_pulse: {
    label: 'Azure Alloy',
    coreLight: '#BAE6FD',
    coreMid: '#3B82F6',
    coreDeep: '#0F172A',
    rim: '#7DD3FC',
    aura: '#38BDF8',
    eyeGlow: '#E0F2FE',
  },
  emerald_orb: {
    label: 'Emerald Chrome',
    coreLight: '#A7F3D0',
    coreMid: '#10B981',
    coreDeep: '#064E3B',
    rim: '#6EE7B7',
    aura: '#10B981',
    eyeGlow: '#ECFDF5',
  },
  sunset_amber: {
    label: 'Solar Gold',
    coreLight: '#FEF3C7',
    coreMid: '#F59E0B',
    coreDeep: '#78350F',
    rim: '#FDE68A',
    aura: '#FBBF24',
    eyeGlow: '#FFFBEB',
  },
  rose_plasma: {
    label: 'Rose Titanium',
    coreLight: '#FBCFE8',
    coreMid: '#EC4899',
    coreDeep: '#500724',
    rim: '#F9A8D4',
    aura: '#F472B6',
    eyeGlow: '#FDF2F8',
  },
  obsidian_neon: {
    label: 'Obsidian Matte',
    coreLight: '#64748B',
    coreMid: '#334155',
    coreDeep: '#09090B',
    rim: '#94A3B8',
    aura: '#22D3EE',
    eyeGlow: '#22D3EE',
  },
};

export const AVATAR_EYE_COLORS: Array<{ key: string; label: string; color: string }> = [
  { key: '#F8FAFC', label: 'Ice White', color: '#F8FAFC' },
  { key: '#38BDF8', label: 'Cyber Cyan', color: '#38BDF8' },
  { key: '#34D399', label: 'Matrix Mint', color: '#34D399' },
  { key: '#A78BFA', label: 'Neural Violet', color: '#A78BFA' },
  { key: '#FBBF24', label: 'Solar Amber', color: '#FBBF24' },
  { key: '#FB7185', label: 'Plasma Rose', color: '#FB7185' },
];

export function getThemeTokens(themeKey: ThemeKey = 'azure', largerText = false): ThemePalette {
  const base = THEMES[themeKey] || THEMES.azure;
  return {
    ...base,
    scale: largerText ? 1.14 : 1.0,
  };
}
