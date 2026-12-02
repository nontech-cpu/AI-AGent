export type ThemeKey = 'azure' | 'indigo' | 'emerald' | 'amber' | 'obsidian';

export type AvatarSkin =
  | 'saptic_classic'
  | 'azure_pulse'
  | 'emerald_orb'
  | 'sunset_amber'
  | 'rose_plasma'
  | 'obsidian_neon';

export type AvatarEyes = 'classic' | 'happy' | 'visor' | 'sparkle' | 'wink' | 'shades';
export type AvatarHat = 'none' | 'crown' | 'cap' | 'wizard' | 'headset' | 'halo' | 'astronaut';
export type AvatarCostume = 'none' | 'coffee' | 'cape' | 'hoodie' | 'jetpack' | 'laptop';

export type AvatarActionMode =
  | 'idle'
  | 'thinking'
  | 'github_push'
  | 'notion_sync'
  | 'calendar_sync'
  | 'celebrate'
  | 'memory_save';

export interface AvatarConfig {
  preset_skin?: AvatarSkin;
  primary_color?: string;
  aura_color?: string;
  eye_color?: string;
  bg_color?: string;
  eye_style?: AvatarEyes;
  hat?: AvatarHat;
  costume?: AvatarCostume;
  companion_voice?: string;
  sounds_enabled?: boolean;
  larger_text?: boolean;
  theme?: ThemeKey;
}

export interface UserProfile {
  public_uid: string;
  username: string;
  first_name?: string;
  persona?: string;
  avatar_config: AvatarConfig;
}

export interface UserPreferences {
  reply_language: string;
  tone: string;
  sounds_enabled: boolean;
  larger_text: boolean;
  theme: ThemeKey;
}

export interface TaskItem {
  id: number;
  title: string;
  description?: string;
  status: 'queue' | 'this_week' | 'today' | 'done' | string;
  column?: string;
  priority?: 'low' | 'medium' | 'high' | string;
  due_date?: string | null;
}

export interface CalendarEvent {
  id: string;
  title: string;
  start: string;
  link?: string | null;
  location?: string;
  description?: string;
  source?: string;
}

export interface ReminderItem {
  id: number;
  title: string;
  category?: string;
  due_date?: string;
  due_time?: string;
  completed?: boolean;
  amount?: number | null;
}

export interface SmartListItem {
  id: number;
  title: string;
  quantity?: string | null;
  checked: boolean;
}

export interface SmartList {
  id: number;
  name: string;
  category?: string;
  items: SmartListItem[];
}

export interface CloudyNode {
  id: string;
  raw_id?: number;
  kind: string;
  title: string;
  content?: string;
  deletable?: boolean;
}

export interface CloudyBubble {
  slug: string;
  name: string;
  color_hex: string;
  icon_name?: string;
  count: number;
  coherence: number;
  tags: string[];
  summary: string;
  items: CloudyNode[];
}

export interface IntegrationCard {
  id: string;
  name: string;
  description: string;
  icon: string;
  connected: boolean;
  account?: string | null;
}

export interface OpenLoop {
  id: number;
  person: string;
  company?: string;
  commitment: string;
}

export interface PendingActionPayload {
  kind: string;
  message?: string;
  masked_email?: string;
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'ai';
  text: string;
  pendingTyping?: boolean;
  pendingAction?: PendingActionPayload | null;
  animationHint?: AvatarActionMode;
  toolCalls?: string[];
  _optimistic?: boolean;
}

export interface SyncSnapshot {
  chat_id: number;
  sync_version: number;
  last_source?: string;
  user_profile: UserProfile;
  preferences: UserPreferences;
  open_loops: OpenLoop[];
  dashboard: {
    user_profile: {
      name: string;
      username?: string;
      public_uid?: string;
      greeting: string;
    };
    tasks_card: { today_count: number; queue_count: number };
    reminders_card: { count: number };
    calendars_card: { events_count: number };
    lists_card: { count: number };
  };
  tasks: {
    board: Record<string, TaskItem[]>;
    all: TaskItem[];
  };
  reminders: {
    section: string;
    count: number;
    reminders: ReminderItem[];
  };
  calendar: {
    view: string;
    is_connected: boolean;
    events_count: number;
    events: CalendarEvent[];
  };
  lists: SmartList[];
  cloudy: {
    bubbles: CloudyBubble[];
    total_nodes?: number;
  };
  chat_history: Array<{ role: string; text?: string; message?: string }>;
  integrations: {
    title: string;
    cards: IntegrationCard[];
  };
  security: {
    vault_locked: boolean;
    code_length: number;
    two_step_wipe: boolean;
  };
}
