import {uploadMedia, uploadError} from './resumable-upload';
import {isXOperation, privateArtifactUrl, signedInBrowserUrl} from './private-artifact';
import {AttachmentCard} from './attachment-card';
import * as FileSystem from 'expo-file-system/legacy';
import * as Updates from 'expo-updates';
import { StatusBar } from 'expo-status-bar';
import Constants from 'expo-constants';
import * as Device from 'expo-device';
import * as Notifications from 'expo-notifications';
import * as SecureStore from 'expo-secure-store';
import { Ionicons } from '@expo/vector-icons';
import { ChatMarkdown, splitLinks } from './chat-markdown';
import { ShapeMessageContext, ShapeRoomContext, type ShapeRoom } from './chat-shapes';
import { readAnswerTo, type AnswerTo, type UserUtterance } from './chat-shapes-answers';
import { SEND_BUSY, SEND_UNKNOWN } from './chat-shapes-answer-sends';
import { readJobReport } from './chat-shapes-job-report';
import { JobReportCard } from './job-report-card';
import { shapeFences, siteFilePath, splitTopFences } from './chat-shapes-plain';
import { CONFIRM_CARD, ConfirmCard, SEND_CARD, SendCard } from './send-card';
import { describe as describeStep, elapsedLabel, KIND as STEP_KIND, summarize as summarizeSteps } from './work-log';
import { Breathe, StepIn } from './motion-bits';
import { ShimmerLine } from './shimmer-line';
import * as ImagePicker from 'expo-image-picker';
import * as DocumentPicker from 'expo-document-picker';
import * as VideoThumbnails from 'expo-video-thumbnails';
import * as ScreenOrientation from 'expo-screen-orientation';
import * as NavigationBar from 'expo-navigation-bar';
import Svg, { Circle } from 'react-native-svg';
import { Fragment, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import {
  ActivityIndicator,
  Alert,
  Animated,
  AppState,
  BackHandler,
  FlatList,
  Image,
  Keyboard,
  KeyboardAvoidingView,
  Linking,
  Modal,
  NativeModules,
  PermissionsAndroid,
  Platform,
  Pressable,
  RefreshControl,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
  type StyleProp,
  type ViewStyle,
  DeviceEventEmitter,
  useWindowDimensions,
} from 'react-native';
import { animateNextLayout, pressedScale } from './motion';
import { MediaGrid } from './media-grid';
import {MediaViewer, mediaKind, uniqueMedia, type GalleryItem} from './media-viewer';
import {AUDIO_FILE, ChatAudio} from './chat-audio';
import { SafeAreaProvider, SafeAreaView, useSafeAreaInsets } from 'react-native-safe-area-context';
import EventSource from 'react-native-sse';
import { PineBudsReadingScreen } from './pinebuds-reading';
import { VoiceDraftView } from './voice-draft-view';
import { WebView } from 'react-native-webview';
import {
  buildChatListItems,
  callDuration,
  callSide,
  collectSavedTurnIds,
  groupLiveTurns,
  mergeRunEvents,
  type AgentRun,
  type ChatListItem as ChatListItemOf,
  type ExecutionEvent,
  type TurnBlock,
  liveLineOf,
} from './chatTimeline';
import { KeepInPlace, LiveLineView } from './live-line-view';
import { AppUpdateBanner, useAppUpdate } from './app-update';
import { TypingDots } from './typing-dots';
import { VoiceHost, useVoice } from './voice-host';
import {DoneDashboard} from './done-dashboard';
import {ui, useUiLanguage, setUiLanguage} from './ui-language';
import { reportLocation, watchLocation } from './location-report';
import { CollabRoomsScreen, CollabChatScreen, type CollabRoomSummary } from './collab';
import { ParallelJobsBar } from './parallel-jobs';
import { ChatModelPicker, type RoomModel } from './chat-model-picker';
import { BACK, RESTARTING, RestartCover, coverIfDown } from './restart-cover';
import { oneLine } from './one-line';

const DEFAULT_API_BASE_URL = 'https://dan.paina.info';
const API_BASE_URL =
  typeof Constants.expoConfig?.extra?.apiBaseUrl === 'string' &&
  Constants.expoConfig.extra.apiBaseUrl.trim()
    ? Constants.expoConfig.extra.apiBaseUrl.trim().replace(/\/+$/, '')
    : DEFAULT_API_BASE_URL;
const LEGACY_BASE_URL = 'https://frontend-mikis-projects-86652663.vercel.app';
const LEGACY_VERCEL_HOST_PATTERN = /^https?:\/\/frontend-[^.]*mikis-projects-86652663\.vercel\.app/i;
const TOKEN_KEY = 'done_mobile_access_token';
const REFRESH_TOKEN_KEY = 'done_mobile_refresh_token';
const PROJECT_KEY = 'done_mobile_project_id';
const HUB_KEY = 'done_mobile_command_center_room';

/** The saved access token is good for a call for a while yet (its JWT expiry, read locally). */
function tokenFresh(token: string) {
  try {
    const part = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    const exp = Number(JSON.parse(atob(part + '='.repeat((4 - part.length % 4) % 4))).exp);
    return exp * 1000 - Date.now() > 10 * 60 * 1000;
  } catch { return false; }
}
const PUSH_KEY = 'done_mobile_push_enabled';
// チャットごとの入力下書き（Web版 dan-chat-draft:<projectId> と同等）
// 部屋を開く一式（/chat/rooms/{id}/open）。欠けた項目は null。
type RoomOpenResponse = {
  room_id: string;
  timings_ms?: Record<string, number>;
  project: ProjectResponse | null;
  messages: MessageResponse[] | null;
  artifacts: ChatArtifactResponse[] | null;
  active: { active: boolean } | null;
  current_run: AgentRun | null;
  execution_events: ExecutionEvent[] | null;
};

// 実使用の体感時間をログ(adb logcat)とバックエンド(/chat/perf)に残す。失敗しても何もしない。
const perfLog = (event: string, ms: number, extra?: Record<string, unknown>, token?: string | null) => {
  console.log(`[perf] ${event} ${Math.round(ms)}ms`, extra ?? '');
  if (!token) return;
  fetch(`${API_BASE_URL}/api/v1/chat/perf`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify({ surface: 'mobile', event, ms, extra, at: new Date().toISOString(), ua: `updates:${Updates.updateId ?? 'embedded'}` }),
  }).catch(() => undefined);
};
console.log(`[perf] startup update=${Updates.updateId ?? 'embedded'} created=${Updates.createdAt ? Updates.createdAt.toISOString() : '-'} channel=${Updates.channel ?? '-'}`);

// 端末内キャッシュ（LINE方式: 手元の写しを先に描き、通信は裏で差分）。
// SecureStore は 2KB 上限なので expo-file-system を使う。失敗しても何もしない。
const CACHE_DIR = `${FileSystem.cacheDirectory ?? FileSystem.documentDirectory ?? ''}dan-cache/`;
const deviceCache = {
  async read<T>(name: string): Promise<T | null> {
    try {
      const raw = await FileSystem.readAsStringAsync(`${CACHE_DIR}${name}.json`);
      return JSON.parse(raw) as T;
    } catch {
      return null;
    }
  },
  write(name: string, data: unknown): void {
    void (async () => {
      try {
        await FileSystem.makeDirectoryAsync(CACHE_DIR, { intermediates: true }).catch(() => undefined);
        await FileSystem.writeAsStringAsync(`${CACHE_DIR}${name}.json`, JSON.stringify(data));
      } catch {
        /* ignore */
      }
    })();
  },
};

const draftStoreKey = (projectId: string) => `done_mobile_draft.${projectId}`;

// サーバー取得のスナップショットでメッセージ一覧を置き換える時、送信直後で
// まだサーバーに保存されていない楽観メッセージ（id が local-*）を残す。
// 送信ボタンを押す直前に発射済みだったポーリング応答が数百ms遅れて着弾すると、
// 丸ごと置き換えでは送ったばかりの吹き出しが一瞬消える（SSEのエコーが届いて
// 復活するまで数秒、thinkingだけが見える）。エコー到着時に local-* は実IDの
// 行へ置き換えられるので、ここで残しても二重表示にはならない。
// 部屋を開いた時に取る件数と、上端まで遡った時に追加で取る件数。ダンの記憶は
// UI の取得件数と無関係なので、画面は「一画面ぶん＋少し」で足りる。
const CHAT_INITIAL_FETCH_LIMIT = 20;
const CHAT_OLDER_FETCH_LIMIT = 100;

function keepLocalOptimistic(
  server: MessageResponse[],
  current: MessageResponse[],
  roomId: string,
): MessageResponse[] {
  // 遡り読み込みで足した行はサーバーの取得窓（最新N件）より古いので server に
  // 含まれないが、削除された訳ではない。窓の下端より古い行はそのまま残す。
  const serverIds = new Set(server.map((m) => m.id));
  const locals = current.filter((m) => m.pending && m.room_id === roomId && !serverIds.has(m.id));
  const oldestServer = server.length
    ? Math.min(...server.map((m) => new Date(m.created_at).getTime() || 0))
    : Infinity;
  const olderKept = current.filter(
    (m) =>
      m.room_id === roomId
      && !m.pending
      && !serverIds.has(m.id)
      && (new Date(m.created_at).getTime() || 0) < oldestServer,
  );
  return locals.length > 0 || olderKept.length > 0 ? [...server, ...olderKept, ...locals] : server;
}
const EAS_PROJECT_ID = 'db295575-26c1-4088-99aa-4887eb27e2e2';
const DanSmsForwarder = NativeModules.DanSmsForwarder as
  | {
      configure(apiBaseUrl: string, deviceToken: string): Promise<boolean>;
      disable(): Promise<boolean>;
      isEnabled(): Promise<boolean>;
      setAllSms?(on: boolean): Promise<boolean>;
      isAllSms?(): Promise<boolean>;
    }
  | undefined;

Notifications.setNotificationHandler({
  handleNotification: async () => ({
    shouldPlaySound: true,
    shouldSetBadge: true,
    shouldShowBanner: true,
    shouldShowList: true,
  }),
});

type UserResponse = {
  id: string;
  email: string;
  display_name: string;
};

// タイムラインの型と並び替えロジックは ./chatTimeline に切り出してある
// （UI抜きで並び順をテストするため。scripts/test_chat_timeline.ts 参照）。

type MessageResponse = {
  id: string;
  room_id?: string;
  sender_name: string;
  sender_type: 'human' | 'ai' | string;
  content: string;
  created_at: string;
  ai_context?: {
    blocks?: TurnBlock[];
    turn_id?: string;
  } | null;
  sender_id?: string | null;
  // 送った瞬間の、まだサーバーに届いていない自分のメッセージ。id は送信時に発行した本物のID（届けば同じ id の
  // 保存行に置き換わる）。並びは「一番下」（端末の時計は使わない。docs/current/chat-timeline-definition.md）。
  pending?: boolean;
};

// チャット FlatList の1行（保存済みメッセージ or ライブのターン吹き出し）。
type ChatListItem = ChatListItemOf<MessageResponse>;

type ProjectResponse = {
  id: string;
  title: string;
  description?: string | null;
  status?: string;
  room_id?: string | null;
  summary?: string | null;
  icon?: string | null;
  unread_count?: number;
  last_message_at?: string | null;
  last_message_preview?: string | null;
  pinned_at?: string | null;
  metadata?: {role?: string};
  // ダンがこのプロジェクトで今まさに作業中か（一覧の「作業中」インジケーター用）
  has_active_run?: boolean;
  updated_at?: string | null;
  created_at: string;
};

type ProjectListResponse = {
  projects: ProjectResponse[];
};

type MessagesListResponse = {
  messages: MessageResponse[];
};

type ChatArtifactResponse = {
  id: string;
  slug: string;
  label?: string | null;
  preview_url?: string | null;
  // The release ledger is the sole authority for where an artifact is served.
  // It is populated only after the dedicated Vercel deployment is live.
  delivery_url?: string | null;
  share_url?: string | null;
  draft_url?: string | null;
  production_url?: string | null;
  custom_domain?: string | null;
  artifact_type?: string | null;
};

type AuthState =
  | { status: 'checking' }
  | { status: 'signed_out' }
  | { status: 'signed_in'; token: string; user: UserResponse };

type StreamEvent =
  | { type: 'user_message'; session_id?: string; created_project_id?: string; message: MessageResponse }
  | { type: 'ai_message'; session_id?: string; created_project_id?: string; message: MessageResponse }
  | { type: 'process'; session_id?: string; created_project_id?: string; step?: { label?: string } }
  | { type: 'done'; session_id?: string; created_project_id?: string }
  | { type: 'error'; session_id?: string; created_project_id?: string; message?: string }
  | { type: string; session_id?: string; created_project_id?: string; [key: string]: unknown };

type ParsedLink = {
  kind: 'link';
  label: string;
  url: string;
};

type ParsedText = {
  kind: 'text';
  value: string;
};

type ParsedMediaContent = {
  images: string[];
  videos: { name: string; url: string }[];
  files: { name: string; url: string }[];
  parts: Array<ParsedText | ParsedLink>;
};

function isMessageResponse(value: unknown): value is MessageResponse {
  if (!value || typeof value !== 'object') return false;
  const message = value as Partial<MessageResponse>;
  return (
    typeof message.id === 'string' &&
    typeof message.content === 'string' &&
    typeof message.created_at === 'string'
  );
}

function upsertMessage(list: MessageResponse[], incoming: MessageResponse) {
  const index = list.findIndex((message) => message.id === incoming.id);
  if (index === -1) return [...list, incoming];
  const next = [...list];
  next[index] = incoming;
  return next;
}

type PendingAttachment = {
  key: string;
  uri: string;
  name: string;
  mime: string;
  kind: 'image' | 'video' | 'file';
  size?: number; // bytes (取得できた場合のみ)
};

// サーバー (app/api/file_routes.py) の MAX_FILE_SIZE と一致させること。
const MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024; // 2 GB, resumable transfer

// Upload one local file to the chat upload endpoint and return its hosted URL.
// React Native FormData takes {uri,name,type}; we must NOT set Content-Type
// ourselves so fetch can add the multipart boundary.
function uploadAttachment(
  att: PendingAttachment,
  token: string,
  onProgress?: (fraction: number) => void,
): Promise<{ kind: PendingAttachment['kind']; name: string; url: string }> {
  // XMLHttpRequest を使うのは upload.onprogress で進捗が取れるため（fetch では不可）。
  // これで LINE 風の円形プログレスを駆動する。
  // すでにサーバーにある添付（取り消して入力欄に戻したもの）はアップロードし直さない。
  if (/^https?:\/\//.test(att.uri) || att.uri.startsWith('/api/v1/files/')) {
    return Promise.resolve({ kind: att.kind, name: att.name, url: att.uri });
  }
  return ensureFreshAccessToken(token).then(fresh => uploadMedia(API_BASE_URL, fresh, att, onProgress)).then(data => ({kind:att.kind,name:att.name,url:data.url}));
}

// 保存済みの本文から、添付の行（mediaTag の形）と残りの文を分ける。取り消されたメッセージを入力欄へ戻す時に使う
// （アップロード済みの添付は URL のまま添付に戻し、送り直しで再アップロードしない）。
function splitMediaTags(content: string): { text: string; attachments: PendingAttachment[] } {
  const attachments: PendingAttachment[] = [];
  const rest: string[] = [];
  for (const line of (content || '').split('\n')) {
    const image = line.match(/^\[添付画像: (\S+)\]$/);
    const other = line.match(/^\[添付(動画|ファイル): (.+) \((\S+)\)\]$/);
    if (image || other) {
      const found = image ? image[1] : other![3];
      const url = found.startsWith('/') ? `${API_BASE_URL}${found}` : found;   // shown in the input's preview, so absolute
      const kind: PendingAttachment['kind'] = image ? 'image' : other![1] === '動画' ? 'video' : 'file';
      const name = image ? url.split('/').pop() || 'image' : other![2];
      attachments.push({ key: `${url}-${attachments.length}`, uri: url, name, mime: kind === 'image' ? 'image/*' : kind === 'video' ? 'video/*' : 'application/octet-stream', kind });
    } else {
      rest.push(line);
    }
  }
  return { text: rest.join('\n').trim(), attachments };
}

function mediaTag(kind: PendingAttachment['kind'], name: string, url: string): string {
  if (kind === 'image') return `[添付画像: ${url}]`;
  if (kind === 'video') return `[添付動画: ${name} (${url})]`;
  return `[添付ファイル: ${name} (${url})]`;
}

// ---- セッション自動更新 ----
// アクセストークンは24時間で失効する。失効(401)を検知したらリフレッシュ
// トークンで新しいペアを取得してリクエストを1回だけ再試行し、使い続ける
// 限りログイン状態を維持する（リフレッシュトークンは使うたび30日延長）。
// リフレッシュも失敗した時だけ本当のログアウト: AppMain が登録する
// onAuthFailure がエラーアラート無しで即ログイン画面へ切り替える。
let onAuthFailure: (() => void) | null = null;
let onTokenRefreshed: ((token: string) => void) | null = null;
let refreshInFlight: Promise<string | null> | null = null;

async function tryRefreshSession(): Promise<string | null> {
  // 同時多発の401（ポーリング群）で refresh を連打しない。1本に相乗りする。
  if (!refreshInFlight) {
    refreshInFlight = (async () => {
      try {
        const stored = await SecureStore.getItemAsync(REFRESH_TOKEN_KEY);
        if (!stored) return null;
        const response = await fetch(`${API_BASE_URL}/api/v1/chat/refresh`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ refresh_token: stored }),
        });
        if (!response.ok) return null;
        const pair = (await response.json()) as {
          access_token?: string;
          refresh_token?: string;
        };
        if (!pair.access_token) return null;
        await SecureStore.setItemAsync(TOKEN_KEY, pair.access_token);
        if (pair.refresh_token) {
          await SecureStore.setItemAsync(REFRESH_TOKEN_KEY, pair.refresh_token);
        }
        onTokenRefreshed?.(pair.access_token);
        return pair.access_token;
      } catch {
        return null;
      }
    })();
    refreshInFlight.finally(() => {
      refreshInFlight = null;
    });
  }
  return refreshInFlight;
}

function isAuthError(error: unknown): boolean {
  return (error as { status?: number } | null)?.status === 401;
}

// ---- 送信前のトークン鮮度保証 ----
// 受信系(ポーリング/既読)は Vercel の rewrite 経由で Cookie が届き、バック
// エンドは Cookie を優先して認証するため、state の Bearer トークンが失効して
// いても 401 を一度も踏まない＝自動リフレッシュが発火しない。一方、送信の
// SSE だけは Route Handler 経由で Bearer のみが使われるので、失効した
// トークンを掴んだまま送信だけが失敗し続ける。送信前に exp をローカルで
// 確認し、失効済み/失効間近なら先にリフレッシュしてから送る。
function tokenExpiresSoon(token: string, withinMs = 120_000): boolean {
  try {
    const payload = token.split('.')[1];
    if (!payload) return false;
    const b64 = payload.replace(/-/g, '+').replace(/_/g, '/');
    const decoded = JSON.parse(atob(b64)) as { exp?: number };
    if (typeof decoded.exp !== 'number') return false;
    return decoded.exp * 1000 - Date.now() < withinMs;
  } catch {
    // 読めないトークンはここで判定せず、失敗時の401リカバリに任せる。
    return false;
  }
}

async function ensureFreshAccessToken(token: string): Promise<string> {
  if (!tokenExpiresSoon(token)) return token;
  const renewed = await tryRefreshSession();
  return renewed ?? token;
}

async function apiRequest<T>(
  endpoint: string,
  options: RequestInit = {},
  token?: string,
  isRetryAfterRefresh = false,
): Promise<T> {
  // 全API呼び出しに30秒のタイムアウトを敷く。素の fetch は TCP がストール
  // すると永久に返らず、それを await している送信フローごと固まる
  // （Send固着の一因）。abort されたら通常のネットワークエラーとして投げる。
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 30_000);
  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}/api/v1${endpoint}`, {
      ...options,
      signal: controller.signal,
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(options.headers ?? {}),
      },
    });
  } catch (error) {
    if (controller.signal.aborted) {
      throw new Error(`Request timed out: ${endpoint}`);
    }
    throw error;
  } finally {
    clearTimeout(timeoutId);
  }

  if (!response.ok) {
    // アクセストークン失効: 自動リフレッシュして1回だけ再試行。
    // リフレッシュ不能なら onAuthFailure がログイン画面へ切り替える。
    if (response.status === 401 && token && !isRetryAfterRefresh) {
      const renewed = await tryRefreshSession();
      if (renewed && renewed !== token) {
        return apiRequest<T>(endpoint, options, renewed, true);
      }
      onAuthFailure?.();
    }
    let detail = '';
    try {
      const body = await response.json();
      detail = body?.detail?.message || body?.detail || body?.message || JSON.stringify(body);
    } catch {
      detail = await response.text().catch(() => '');
    }
    // Attach the HTTP status so callers can tell a real auth failure (401)
    // apart from a transient network/server error.
    const error = new Error(detail || `Request failed: ${response.status}`) as Error & {
      status?: number;
    };
    error.status = response.status;
    throw error;
  }

  if (response.status === 204) return {} as T;
  return response.json() as Promise<T>;
}

function formatTime(value?: string | null) {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleString('ja-JP', {
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function projectTime(project: ProjectResponse) {
  return project.last_message_at || project.updated_at || project.created_at;
}

function normalizeUrl(raw: string) {
  let value = raw.trim().replace(/\s+(?=\/)/g, '');
  value = value.replace(/[)\],.;"'`]+$/, '');

  // PC内だけで通じる住所（localhost / 127.0.0.1、ポートは何番でも）は公開の入口へ読み替える。
  // :3000 だけを外していた頃は http://localhost:8000/api/v1/files/x.mp4 が dan.paina.info:8000 になり、
  // 外から閉じたポートを待ち続けて動画が開かなかった（2026-10-04）。
  value = value.replace(/^https?:\/\/(?:localhost|127\.0\.0\.1)(?::\d+)?(?=[/?#]|$)/i, API_BASE_URL);

  if (value.toLowerCase().startsWith(LEGACY_BASE_URL.toLowerCase())) {
    value = API_BASE_URL + value.slice(LEGACY_BASE_URL.length);
  }
  if (LEGACY_VERCEL_HOST_PATTERN.test(value)) {
    value = value.replace(LEGACY_VERCEL_HOST_PATTERN, API_BASE_URL);
  }

  value = value.replace(
    new RegExp(`^${API_BASE_URL.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}/artifacts/`, 'i'),
    `${API_BASE_URL}/preview/`,
  );
  if (value.startsWith('/artifacts/')) return `${API_BASE_URL}${value.replace('/artifacts/', '/preview/')}`;
  if (value.startsWith('/')) return `${API_BASE_URL}${value}`;

  if (/^[A-Za-z]:[\\/]/.test(value)) {
    const filename = value.replace(/\\/g, '/').split('/').pop();
    return filename ? `${API_BASE_URL}/api/v1/files/${filename}` : value;
  }

  return value;
}

function cleanArtifactUrl(artifact: ChatArtifactResponse): string | null {
  // Never construct a URL from the artifact name.  That was the old APK
  // behaviour: it silently sent an artifact without a release to the retired
  // done-studio/preview/<slug> route and presented its 404 as an app failure.
  // The server supplies delivery_url from the publication ledger once the
  // dedicated Vercel release has actually been promoted.
  const authoritative =
    artifact.production_url ||
    (artifact.custom_domain ? `https://${artifact.custom_domain}` : null) ||
    artifact.delivery_url;

  if (!authoritative) return null;
  try {
    return new URL(authoritative).toString();
  } catch {
    return null;
  }
}

// ダンのファイル（この入口の /api/v1/files/<名前>）か。アプリが自分で読む（画像・動画として出す）のはこれだけ。
// React Native の画像・動画の読み込みは Cookie を止められないので、外の画像・動画は押せば開くリンクにする
// （Web は外の画像を Cookie なし・Referer なしで出す。frontend/src/lib/chat-media.ts）。同じ入口のほかの道は読まない。
function isDanFile(url: string) {
  return url.startsWith(`${API_BASE_URL}/`) && siteFilePath(url.slice(API_BASE_URL.length)) !== null;
}

// 本文から画像・動画・ファイルの印とリンクを読み取る。一番外側のコードブロック（部品の ```openui-lang も、ほかの言語も）の
// 中は読まない（中身をそのまま残す。部品の名前や画像の値に書いた [添付画像: …] を、部品を文章にする前に抜き出さない）。
function parseRichContent(content: string): ParsedMediaContent {
  const images: string[] = [];
  const videos: { name: string; url: string }[] = [];
  const files: { name: string; url: string }[] = [];
  const link = (label: string, url: string) => `[${label.replace(/[[\]]/g, '')}](${url})`;
  // 外のサイトの https の添付はリンクに、この入口のほかの道などは読まずに印を文字のまま残す
  const outside = (whole: string, label: string, url: string) => (/^https:\/\//i.test(url) && !url.startsWith(`${API_BASE_URL}/`) ? link(label, url) : whole);

  const read = (s: string) => s
    // 絵をリンクで包んだ物（ダンが貼る作品のタイムラインのサムネ [![題](絵)](/production-workspace?…)）は、
    // 絵を出したうえで、押せば開くリンクを残す（包みを外さないと中の絵だけが抜けて、リンクが消えていた）。
    .replace(/\[!\[([^\]]*)\]\(([^)]+)\)\]\(([^)]+)\)/g, (_, alt: string, img: string, href: string) => {
      const target = normalizeUrl(href);
      const pic = normalizeUrl(img);
      if (isDanFile(pic)) images.push(pic);
      const label = isEditorUrl(target) ? `🎬 ${alt || ui('Timeline', 'タイムライン')}${ui(' (open timeline)', '（タイムラインを開く）')}` : (alt || target);
      return link(label, target);
    })
    .replace(/!\[([^\]]*)\]\(([^)]+)\)/g, (_, name: string, url: string) => {
      const normalized = normalizeUrl(url);
      if (isDanFile(normalized)) { images.push(normalized); return ''; }
      return link(name || ui('Image', '画像'), normalized);
    })
    .replace(/\[添付画像: ([^\]]+)\]/g, (whole: string, raw: string) => {
      const normalized = normalizeUrl(raw);
      if (isDanFile(normalized)) { images.push(normalized); return ''; }
      return outside(whole, ui('Image', '画像'), normalized);
    })
    .replace(/\[添付動画: (.+?) \((.+?)\)\](?:\s*※分析に失敗しました)?/g, (whole: string, name: string, url: string) => {
      const normalized = normalizeUrl(url);
      if (isDanFile(normalized)) { videos.push({ name, url: normalized }); return ''; }
      return outside(whole, name, normalized);
    })
    .replace(/\[添付ファイル: (.+?) \((.+?)\)\]/g, (_, name: string, url: string) => {
      const normalized = normalizeUrl(url);
      if (isDanFile(normalized) && (/\.(mp4|mov|m4v|webm|avi|mkv)$/i.test(name) || /\.(mp4|mov|m4v|webm|avi|mkv)(?:[?#].*)?$/i.test(normalized))) {
        videos.push({ name, url: normalized });
      } else {
        files.push({ name, url: normalized });
      }
      return '';
    });

  const unwrapped = content.replace(/<dan-context>[\s\S]*?<\/dan-context>/g, '');
  const text = splitTopFences(unwrapped).map((p) => (p.code ? p.text : read(p.text))).join('').trim();

  const parts: Array<ParsedText | ParsedLink> = [];
  for (const piece of splitTopFences(text)) {
    if (piece.code) {
      parts.push({ kind: 'text', value: piece.text });
      continue;
    }
    const markdownLinkPattern = /\[([^\]]+)\]\(([^)]+)\)/g;
    let lastIndex = 0;
    let match: RegExpExecArray | null;
    while ((match = markdownLinkPattern.exec(piece.text)) !== null) {
      if (match.index > lastIndex) {
        parts.push({ kind: 'text', value: piece.text.slice(lastIndex, match.index) });
      }
      parts.push({ kind: 'link', label: match[1], url: normalizeUrl(match[2]) });
      lastIndex = match.index + match[0].length;
    }
    if (lastIndex < piece.text.length) {
      parts.push({ kind: 'text', value: piece.text.slice(lastIndex) });
    }
  }

  return { images, videos, files, parts };
}

function openUrl(url: string) {
  void Linking.openURL(url).catch(() => {
    Alert.alert('Open failed', url);
  });
}

// ブラウザで開く時にダンのログインを渡す先: ダンの入口の画面と、成果物の公開先（dan-site-*.vercel.app）。
// 外のサイトには渡さない（入館証はダンの入口にしか出さず、ほかの住所にはそのまま進むだけ）。
function needsDanSignIn(url: string) {
  try {
    const u = new URL(url);
    if (u.origin === new URL(API_BASE_URL).origin) return !isDanFile(url);
    return u.protocol === 'https:' && /^dan-site-[\w-]+\.vercel\.app$/.test(u.hostname);
  } catch { return false; }
}

// 制作エディター（/production-workspace?room_id=…）の住所か。PC では別窓で開く物で、アプリでは中の画面で開く。
function isEditorUrl(url: string) {
  try {
    const u = new URL(url);
    return u.origin === new URL(API_BASE_URL).origin && /^\/production-workspace\/?$/.test(u.pathname) && !!u.searchParams.get('room_id');
  } catch { return false; }
}

// 台本室。アプリの中のページとして開く（12-28 本人「リンクというかページで出せ」）。
function isScriptUrl(url: string) {
  return url.startsWith(`${API_BASE_URL}/script-listen`);
}

function isVoiceDraftUrl(url: string) {
  try {
    const page = new URL(url);
    return page.origin === new URL(API_BASE_URL).origin && /^\/voice-draft\/?$/.test(page.pathname);
  } catch { return false; }
}

// スマホの形で開く印（phone=1）を付けた、入口の中の道（/production-workspace?…）。
function editorPath(url: string) {
  const u = new URL(url);
  u.searchParams.set('phone', '1');
  return `${u.pathname}${u.search}`;
}

function isArtifactUrl(url: string) {
  return /\/(?:artifacts|preview)\/[\w-]+/i.test(url);
}

function artifactTitleFromUrl(url: string) {
  const match = url.match(/\/(?:artifacts|preview)\/([\w-]+)/i);
  return match ? match[1].replace(/[-_]/g, ' ') : 'Artifact';
}

// Inline markdown for chat text: **bold**, *italic* / _italic_, `code`.
// Kept intentionally minimal — we render as nested <Text> spans so the
// parent's selection + line-wrap behavior survives. Returns React nodes
// so callers can drop them straight into a <Text>.
const INLINE_MD_TOKEN = /(\*\*[^*\n]+?\*\*|__[^_\n]+?__|`[^`\n]+?`|(?<![*\w])\*[^*\n]+?\*(?!\*)|(?<![_\w])_[^_\n]+?_(?!_))/g;

function renderInlineMarkdown(text: string, keyPrefix: string): ReactNode[] {
  const parts = text.split(INLINE_MD_TOKEN);
  return parts.filter(Boolean).map((part, idx) => {
    const key = `${keyPrefix}-${idx}`;
    if ((part.startsWith('**') && part.endsWith('**')) || (part.startsWith('__') && part.endsWith('__'))) {
      return (
        <Text key={key} style={styles.mdBold}>
          {part.slice(2, -2)}
        </Text>
      );
    }
    if (part.startsWith('`') && part.endsWith('`') && part.length > 2) {
      return (
        <Text key={key} style={styles.mdCode}>
          {part.slice(1, -1)}
        </Text>
      );
    }
    if (
      (part.startsWith('*') && part.endsWith('*') && !part.startsWith('**') && part.length > 2) ||
      (part.startsWith('_') && part.endsWith('_') && !part.startsWith('__') && part.length > 2)
    ) {
      return (
        <Text key={key} style={styles.mdItalic}>
          {part.slice(1, -1)}
        </Text>
      );
    }
    return <Fragment key={key}>{part}</Fragment>;
  });
}

// 動画のサムネ（最初のフレーム）を生成して表示する。Web版の <video> が
// 自動でフレームを見せるのに合わせ、APKでも「何の動画か」が一目で分かるようにする。
// expo-video-thumbnails はローカル/リモート両方の URI に対応。ファイル名は出さない。
function VideoThumb({
  uri,
  style,
  onPress,
  small = false,
  progress,
}: {
  uri: string;
  style?: StyleProp<ViewStyle>;
  onPress?: () => void;
  small?: boolean;
  progress?: number;
}) {
  const [thumb, setThumb] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setThumb(null);
    setFailed(false);
    (async () => {
      try {
        const result = await VideoThumbnails.getThumbnailAsync(uri, { time: 1000, quality: 0.6 });
        if (!cancelled) setThumb(result.uri);
      } catch {
        if (!cancelled) setFailed(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [uri]);

  // アップロード中: 動画は即表示しつつ、円形リングが満ちていく（LINE風）。
  const uploading = typeof progress === 'number' && progress < 1;

  const inner = (
    <View style={[styles.videoThumbWrap, style]}>
      {thumb ? <Image source={{ uri: thumb }} style={StyleSheet.absoluteFill} resizeMode="cover" /> : null}
      {uploading ? (
        <View style={styles.videoCenterOverlay}>
          <CircularProgress size={small ? 28 : 48} stroke={small ? 3 : 4} progress={progress} />
        </View>
      ) : thumb ? (
        // 再生バッジ。添付チップ(small)では小さく半透明にして後ろの動画が見えるようにする。
        <View style={small ? styles.videoPlayBadgeSmall : styles.videoPlayBadge} pointerEvents="none">
          <Ionicons name="play" size={small ? 11 : 18} color={small ? '#162e27' : '#f6f7f3'} />
        </View>
      ) : failed ? (
        <Ionicons name="videocam" size={small ? 18 : 24} color="#304d40" />
      ) : (
        <ActivityIndicator color="#245e49" size="small" />
      )}
    </View>
  );

  return onPress ? <Pressable onPress={onPress}>{inner}</Pressable> : inner;
}

// LINE風アップロード進捗の円形リング（react-native-svg）。progress: 0..1。
function CircularProgress({
  size = 46,
  stroke = 4,
  progress,
}: {
  size?: number;
  stroke?: number;
  progress: number;
}) {
  const p = Math.max(0, Math.min(1, progress));
  const r = (size - stroke) / 2;
  const circumference = 2 * Math.PI * r;
  const offset = circumference * (1 - p);
  const half = size / 2;
  return (
    <Svg width={size} height={size}>
      <Circle cx={half} cy={half} r={r} stroke="rgba(255,255,255,0.28)" strokeWidth={stroke} fill="none" />
      <Circle
        cx={half}
        cy={half}
        r={r}
        stroke="#ffffff"
        strokeWidth={stroke}
        fill="none"
        strokeDasharray={circumference}
        strokeDashoffset={offset}
        strokeLinecap="round"
        transform={`rotate(-90 ${half} ${half})`}
      />
    </Svg>
  );
}

// アプリ内・全画面の動画プレイヤー（expo-video のネイティブプレイヤー）。
// 外部ブラウザを開かず、音だけ問題も解消、ネイティブコントロールで全画面再生できる。
function RichMessageContent({
  content,
  mine,
  onOpenUrl,
  onPlayVideo,
  videoProgress,
}: {
  content: string;
  mine: boolean;
  onOpenUrl: (url: string) => void;
  onPlayVideo?: (url: string,kind?:GalleryItem['kind']) => void;
  videoProgress?: number;
}) {
  const parsed = useMemo(() => parseRichContent(content), [content]);
  const isUploading = typeof videoProgress === 'number' && videoProgress < 1;

  return (
    <View style={styles.messageContentWrap}>
      <MediaGrid items={[...parsed.images.map(url=>({url,kind:'image' as const})),...(isUploading?[]:parsed.videos.map(v=>({url:v.url,name:v.name,kind:'video' as const})))]} width={240} onOpenMedia={onPlayVideo}/>
      {isUploading&&parsed.videos.map((v,i)=><VideoThumb key={`${v.url}-${i}`} uri={v.url} style={styles.messageVideoThumb} progress={videoProgress}/>)}

      {parsed.files.map((file, index) => isDanFile(file.url) && (AUDIO_FILE.test(file.name || '') || AUDIO_FILE.test(file.url)) ? (
        <ChatAudio key={`${file.url}-${index}`} name={file.name || file.url} url={file.url} mine={mine} />
      ) : (
        <Pressable
          key={`${file.url}-${index}`}
          onPress={() => onOpenUrl(file.url)}
          style={[styles.mediaCard, mine && styles.myMediaCard]}
        >
          <Ionicons name={/\.(mp3|wav|m4a|aac|ogg|flac|opus)(\?|$)/i.test(file.name||file.url)?'musical-notes-outline':'document-text-outline'} size={28} color={mine?'#fff':'#315c4c'}/>
          <Text style={[styles.mediaCardTitle, mine && styles.myMessageText]} numberOfLines={1}>
            {/\.(mp3|wav|m4a|aac|ogg|flac|opus)(\?|$)/i.test(file.name||file.url)?ui('Audio','音声'):ui('File','ファイル')}</Text>
          <Text style={[styles.mediaCardUrl, mine && styles.myMediaCardUrl]} numberOfLines={2}>
            {file.name || file.url}
          </Text>
        </Pressable>
      ))}

      {parsed.parts.length > 0 ? (
        // 段落・見出し・表に分けて描く（表は横にずらして読める表に）。文中の太字・リンクはこれまでどおり。
        // 直接なぞり選択。初回長押しで複数メッセージへ選択が飛び散る暴発は
        // リスト側の removeClippedSubviews を無効化して抑えている（選択状態が
        // クリップ済み行の TextView に残って再利用されるのが原因）。
        <ChatMarkdown
          text={parsed.parts.map((part) => (part.kind === 'link' ? `[${part.label}](${part.url})` : part.value)).join('')}
          textStyle={[styles.messageText, mine && styles.myMessageText]}
          renderText={(text, key) =>
            splitLinks(text).map((part, index) =>
              part.kind === 'link' ? (
                <Text
                  key={`${key}-${index}`}
                  onPress={() => onOpenUrl(part.url)}
                  style={[styles.messageLink, mine && styles.myMessageLink]}
                >
                  {part.label}
                </Text>
              ) : (
                <Text key={`${key}-${index}`}>{renderInlineMarkdown(part.value, `${key}-md-${index}`)}</Text>
              ),
            )
          }
        />
      ) : null}
    </View>
  );
}

// 作業の一覧（「N件の作業」の折りたたみ・途中の説明文・作業の種類の札）を出すか。2026-10-23 から既定は出さない
// （ダン開発室「返事を人の短さに」）。作業中は3つの点と今していることの1行だけ。戻す時は EXPO_PUBLIC_DAN_SHOW_WORK=1 で作り直す。
const SHOW_WORK = process.env.EXPO_PUBLIC_DAN_SHOW_WORK === '1';

// A run of tool/reasoning/error steps, collapsed under "N件の作業 を表示" —
// the same inline-timeline treatment the web chat gives ai_context.blocks.
// 畳んだ物を開け閉めしても、押した見出しを画面の同じ位置に留める（チャットの一覧は下から積む作りなので、
// 開くと上へ伸びて見出しが画面の外へ逃げていた）。一覧の側が、開け閉めの前後で見出しの位置を測ってずれを戻す。

function TurnToolGroup({ items, defaultOpen = false, live = false, startedMs }: { items: TurnBlock[]; defaultOpen?: boolean; live?: boolean; startedMs?: number }) {
  const [open, setOpen] = useState(defaultOpen);
  const [expanded, setExpanded] = useState<number | null>(null);
  const keep = useContext(KeepInPlace);
  const header = useRef<View>(null);
  const before = useRef<number | null>(null);
  // 押した瞬間の見出しの位置を測ってから開け閉めし、描画の前（同じフレーム）にずれた分だけ一覧を戻す。
  // 測る・戻すを少し後でやると、伸びた画面が一瞬見えてちらついた。
  const toggle = () => {
    if (keep && header.current) {
      header.current.measureInWindow((_x, y) => { before.current = y; setOpen((o) => !o); });
    } else {
      setOpen((o) => !o);
    }
  };
  useLayoutEffect(() => {
    if (before.current === null || !header.current || !keep) return;
    const was = before.current;
    before.current = null;
    header.current.measureInWindow((_x, y) => { if (Math.abs(y - was) > 1) keep(y - was); });
  }, [open, keep]);
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!live || !startedMs) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [live, startedMs]);
  const steps = items.map(describeStep);
  const kinds = summarizeSteps(items);
  const current = live ? [...steps].reverse().find((st) => st.kind !== 'think') : undefined;
  return (
    <View style={styles.toolGroup}>
      <Pressable ref={header} onPress={toggle} style={styles.toolGroupHeader} hitSlop={6}>
        <Ionicons name={open ? 'chevron-down' : 'chevron-forward'} size={13} color="#59685f" />
        <Text style={styles.toolGroupLabel}>{live ? '作業中' : `${items.length}件の作業`}</Text>
        <View style={styles.kindChips}>
          {kinds.slice(0, 4).map((k) => (
            <View key={k.kind} style={styles.kindChip}>
              <Ionicons name={STEP_KIND[k.kind].icon as any} size={11} color="#245e49" />
              <Text style={styles.kindChipText}>{k.n}</Text>
            </View>
          ))}
        </View>
        {live && startedMs ? <Text style={styles.toolGroupTime}>{elapsedLabel(now - startedMs)}</Text> : null}
      </Pressable>
      {live && current && !open ? (
        // 今している1手: 文字の上を淡い光が流れる（通話画面の一行と同じ動き）
        <View style={styles.toolGroupNow}>
          <ShimmerLine text={`${current.title}${current.detail ? ` — ${current.detail}` : ''}`} color="#59685f" fontSize={12} height={18} />
        </View>
      ) : null}
      {open ? (
        <View style={styles.toolGroupBody}>
          {steps.map((st, i) => {
            const isErr = st.kind === 'error';
            const isNow = live && i === steps.length - 1;
            const isOpen = expanded === i;
            return (
              <StepIn key={i} animate={live}>
              <Pressable onPress={() => (st.detail || st.title.length > 60) && setExpanded(isOpen ? null : i)} style={styles.toolRow}>
                <Breathe active={isNow}>
                  <Ionicons
                    name={STEP_KIND[st.kind].icon as any}
                    size={14}
                    color={isErr ? '#c0442e' : isNow ? '#245e49' : '#7a8f86'}
                    style={styles.toolRowIcon}
                  />
                </Breathe>
                <View style={styles.toolRowMain}>
                  <Text style={[styles.toolRowText, isErr && styles.toolRowErr, st.kind === 'think' && styles.toolRowThink]} numberOfLines={isOpen ? undefined : 2}>
                    {st.title}
                  </Text>
                  {st.detail && isOpen && /^[+-]|^@@/m.test(st.detail) && st.kind === 'edit' ? (
                    // ファイルの編集は、変わった所を赤（消した行）と緑（足した行）で
                    <ChatMarkdown text={'```diff\n' + st.detail + '\n```'} textStyle={styles.toolRowDetail} renderText={(t) => t} />
                  ) : st.detail ? (
                    <Text style={styles.toolRowDetail} numberOfLines={isOpen ? undefined : 1} selectable={isOpen}>
                      {st.detail}
                    </Text>
                  ) : null}
                </View>
              </Pressable>
              </StepIn>
            );
          })}
        </View>
      ) : null}
    </View>
  );
}

// Render an AI message's full inline timeline (text segments + tool groups),
// matching the PC web chat. Intermediate narration text is dimmed; the last
// text segment is the real answer.
// A short snippet around the matched keyword (match shown highlighted) for the
// search hit-list. Strips attachment/tool markup so the text reads clean.
function renderSearchSnippet(content: string, query: string) {
  const clean = (content || '')
    .replace(/\[(添付[^\]]*|画像生成[^\]]*|TOOL:[^\]]*)\]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  const q = query.trim();
  const idx = q ? clean.toLowerCase().indexOf(q.toLowerCase()) : -1;
  if (idx === -1) {
    return (
      <Text style={styles.searchHitText} numberOfLines={2}>
        {clean.slice(0, 140)}
        {clean.length > 140 ? '…' : ''}
      </Text>
    );
  }
  const start = Math.max(0, idx - 40);
  const end = Math.min(clean.length, idx + q.length + 80);
  return (
    <Text style={styles.searchHitText} numberOfLines={2}>
      {start > 0 ? '…' : ''}
      {clean.slice(start, idx)}
      <Text style={styles.searchHitMark}>{clean.slice(idx, idx + q.length)}</Text>
      {clean.slice(idx + q.length, end)}
      {end < clean.length ? '…' : ''}
    </Text>
  );
}

// 文章の中の、ファイル・画像・動画の印（RichMessageContent が表示に変えるもの）。一番外側のコードブロック（部品を含む）の中は見ない
const MEDIA_TAG = /!\[[^\]]*\]\([^)]+\)|\[添付(?:画像|動画|ファイル): [^\]]+\]/g;
const mediaTags = (text: string) => splitTopFences(text).flatMap((p) => (p.code ? [] : p.text.match(MEDIA_TAG) || []));

function AiTurnBlocks({
  blocks,
  mine,
  onOpenUrl,
  onPlayVideo,
  defaultOpen = false,
  settled = false,
  live = false,
  startedMs,
}: {
  blocks: TurnBlock[];
  mine: boolean;
  settled?: boolean;
  live?: boolean;
  startedMs?: number;
  onOpenUrl: (url: string) => void;
  onPlayVideo?: (url: string,kind?:GalleryItem['kind']) => void;
  defaultOpen?: boolean;
}) {
  const grouped: Array<{ kind: 'text'; text: string } | { kind: 'tools'; items: TurnBlock[] }> = [];
  for (const b of blocks) {
    if (b.type === 'thinking') continue; // 思考の要約は作業中の1行と一覧だけに使う
    if (b.type === 'text' || b.type === 'reasoning') {
      const t = (b.text || '').trim();
      if (!t) continue;
      grouped.push({ kind: 'text', text: t });
    } else {
      const last = grouped[grouped.length - 1];
      if (last && last.kind === 'tools') last.items.push(b);
      else grouped.push({ kind: 'tools', items: [b] });
    }
  }
  const lastTextIndex = grouped.reduce((acc, g, i) => (g.kind === 'text' ? i : acc), -1);
  const lastToolsIndex = grouped.reduce((acc, g, i) => (g.kind === 'tools' ? i : acc), -1);
  if (settled && lastTextIndex >= 0) {
    // 回答が出て止まった後: 途中の宣言は作業ログに畳み、見えるのは最後の文章と、途中で出したファイル・画像・動画だけ。
    const log: TurnBlock[] = [];
    const earlier: string[] = [];
    grouped.forEach((g, i) => {
      if (i === lastTextIndex) return;
      if (g.kind === 'tools') { log.push(...g.items); return; }
      log.push({ type: 'reasoning', text: g.text } as TurnBlock);
      earlier.push(...mediaTags(g.text));
    });
    const final = (grouped[lastTextIndex] as { kind: 'text'; text: string }).text;
    // 途中の文章の添付は、最後の返事に添付が無い時だけ、同じ物は1回だけ出す（書き直す前の下書きの動画が2本並んでいた。
    // PC の frontend/src/lib/chat-media.ts earlierTurnMedia と同じ決まり）
    const media = mediaTags(final).length > 0 ? [] : [...new Set(earlier)];
    return (
      <View>
        {SHOW_WORK && log.length > 0 ? <TurnToolGroup items={log} defaultOpen={false} /> : null}
        {media.length > 0 ? (
          <RichMessageContent content={media.join('\n')} mine={mine} onOpenUrl={onOpenUrl} onPlayVideo={onPlayVideo} />
        ) : null}
        <RichMessageContent content={final} mine={mine} onOpenUrl={onOpenUrl} onPlayVideo={onPlayVideo} />
      </View>
    );
  }
  if (!SHOW_WORK) {
    // 作業中: 途中で出したファイル・画像だけ（文章は出さない。途中の説明か書きかけの返事かは終わるまで分からない。
    // 返事は保存されてから出る。その下の1行は吹き出しの側が出す。PC の InlineProcessBlock と同じ）
    const media = grouped.flatMap((g) => (g.kind === 'text' ? mediaTags(g.text) : []));
    if (media.length === 0) return null;
    return <RichMessageContent content={media.join('\n')} mine={mine} onOpenUrl={onOpenUrl} onPlayVideo={onPlayVideo} />;
  }
  return (
    <View>
      {grouped.map((g, i) =>
        g.kind === 'text' ? (
          <View key={i} style={i !== lastTextIndex ? styles.mutedSegment : undefined}>
            <RichMessageContent content={g.text} mine={mine} onOpenUrl={onOpenUrl} onPlayVideo={onPlayVideo} />
          </View>
        ) : (
          <TurnToolGroup key={i} items={g.items} defaultOpen={defaultOpen}
            live={live && i === lastToolsIndex} startedMs={live ? startedMs : undefined} />
        ),
      )}
    </View>
  );
}

// 部品の答えの送信（handleSend の answer）。onSaved/onFailed は1回だけ、onEnded は通信が終わった時に1回
type ShapeAnswerSend = {
  answerTo: AnswerTo;
  id: string;
  background?: boolean;
  onSaved: (msg: MessageResponse, reply?: { started?: boolean | null; start?: string | null }) => void;
  onFailed: (why: string) => void;
  onEnded?: (startSeen: boolean) => void;
};
type AnswerTrack = { saved: MessageResponse | null; startSeen: boolean };

// 送信の瞬間にクライアントが本物のメッセージIDを発行する（Web版と同じ「完全形」）。
// サーバーはこのUUIDをそのまま chat_messages の行IDにするので、キャンセルが
// いつ届いてもIDで確実に削除できる。
function uuidv4(): string {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

async function streamDanMessage(
  token: string,
  content: string,
  roomId: string,
  onEvent: (event: StreamEvent) => void,
  options?: {
    clientMessageId?: string;
    timelineRefs?: { content_id: string; title: string }[];
    // 部品（選択ボタン・入力欄）の答えの照合情報（どの返事のどの部品への答えか）
    answerTo?: AnswerTo;
    // 呼び出し側が途中キャンセルできるよう、接続を閉じるハンドルを渡す
    registerCancel?: (close: () => void) => void;
  },
): Promise<void> {
  return new Promise((resolve, reject) => {
    const source = new EventSource(`${API_BASE_URL}/api/v1/chat/dan/messages/stream`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({
        content,
        session_id: roomId,
        ...(options?.clientMessageId ? { client_message_id: options.clientMessageId } : {}),
        ...(options?.timelineRefs?.length ? { timeline_refs: options.timelineRefs } : {}),
        ...(options?.answerTo ? { answer_to: options.answerTo } : {}),
      }),
      pollingInterval: 0,
    });

    // ---- 決着保証（Send永久固着の根治） ----
    // この Promise が pending のまま残ると呼び出し側の後始末が走らず、送信中
    // フラグが立ちっぱなしになる（＝全チャットの Send が死に、アプリ再起動で
    // しか直らない）。react-native-sse は pollingInterval:0 だと「HTTP 200 の
    // まま途中切断」（Vercel/トンネルのストリーム打ち切り）で message も error
    // も close も一切発火しない。そこでイベント任せをやめ、ウォッチドッグが
    // XHR の実状態を直接見て必ず有限時間で決着させる:
    //   ① readyState=DONE なのに done/cancelled 未着 → 途中切断として reject
    //   ② 受信バイトが90秒伸びない → 死んだ接続として reject
    // サーバーは20秒ごとに keepalive コメント行を流す。コメント行はライブラリ
    // が message として dispatch しないが responseText は伸びるので、②の判定は
    // 無言の長い作業中でも keepalive だけで生き続ける（誤爆＝4回連続欠落時のみ）。
    // reject は「送信失敗」の確定ではない: 成否は呼び出し側のサーバー照合
    // （reconcile）が決める。
    let settled = false;
    let watchdog: ReturnType<typeof setInterval> | null = null;
    const settle = (finish: () => void) => {
      if (settled) return;
      settled = true;
      if (watchdog) clearInterval(watchdog);
      source.close();
      finish();
    };
    let lastActivityAt = Date.now();
    let lastSeenBytes = 0;
    watchdog = setInterval(() => {
      const xhr = (source as unknown as { _xhr?: XMLHttpRequest | null })._xhr;
      if (!xhr) return; // 初回接続前（ライブラリは500ms後にopenする）
      const bytes = typeof xhr.responseText === 'string' ? xhr.responseText.length : 0;
      if (bytes !== lastSeenBytes) {
        lastSeenBytes = bytes;
        lastActivityAt = Date.now();
        return;
      }
      if (xhr.readyState === 4 /* DONE */) {
        settle(() => reject(new Error('Connection to DAN was interrupted.')));
        return;
      }
      if (Date.now() - lastActivityAt > 90_000) {
        settle(() => reject(new Error('DAN response timed out.')));
      }
    }, 5_000);
    // ユーザーの停止操作用ハンドル。閉じたら正常終了として解決する
    // （中断の後始末は呼び出し側のキャンセル処理が行う）。
    options?.registerCancel?.(() => settle(resolve));

    source.addEventListener('message', (event) => {
      lastActivityAt = Date.now();
      if (!event.data) return;
      let parsed: StreamEvent;
      try {
        parsed = JSON.parse(String(event.data)) as StreamEvent;
      } catch {
        return;
      }

      onEvent(parsed);

      if (parsed.type === 'error') {
        settle(() =>
          reject(new Error(typeof parsed.message === 'string' ? parsed.message : 'DAN returned an error.')),
        );
      } else if (parsed.type === 'done' || parsed.type === 'cancelled') {
        // cancelled = ターンが中断された（この端末または別端末のキャンセル）。
        // エラーではなく正常終了として扱う（Web版と同じ）。
        settle(resolve);
      }
    });

    source.addEventListener('error', (event) => {
      // react-native-sse はエラーイベントに HTTP ステータス(xhrStatus)を載せる。
      // 401 を「接続失敗」と混同すると認証切れから永遠に回復できないため、
      // ステータスを error.status に引き継いで呼び出し側で判別できるようにする。
      const status = (event as { xhrStatus?: number } | null)?.xhrStatus;
      const err = new Error('Could not connect to DAN.') as Error & { status?: number };
      if (typeof status === 'number' && status > 0) err.status = status;
      settle(() => reject(err));
    });
    // 何らかの経路で接続が閉じられた場合の最終防衛（未決着なら切断扱い）。
    source.addEventListener('close', () => {
      settle(() => reject(new Error('Connection to DAN was closed.')));
    });
  });
}

type ActionSheetState = {
  project: ProjectResponse;
  mode: 'menu' | 'confirm-delete';
};

function ProjectActionSheet({
  sheet,
  insetsBottom,
  onClose,
  onPin,
  onRequestDelete,
  onConfirmDelete,
}: {
  sheet: ActionSheetState | null;
  insetsBottom: number;
  onClose: () => void;
  onPin: (project: ProjectResponse) => void;
  onRequestDelete: (project: ProjectResponse) => void;
  onConfirmDelete: (project: ProjectResponse) => void;
}) {
  const visible = sheet !== null;
  // Keep rendering the previous project's content during the slide-out so
  // the labels don't pop to empty as the user dismisses the sheet.
  const lastSheetRef = useRef<ActionSheetState | null>(sheet);
  if (sheet) lastSheetRef.current = sheet;
  const active = sheet ?? lastSheetRef.current;
  if (!active) return null;

  const { project, mode } = active;
  const pinned = !!project.pinned_at;

  return (
    <Modal visible={visible} transparent animationType="slide" onRequestClose={onClose} statusBarTranslucent>
      <View style={styles.sheetRoot}>
        <Pressable style={styles.sheetBackdrop} onPress={onClose} />
        <View style={[styles.sheet, { paddingBottom: Math.max(insetsBottom, 12) + 12 }]}>
          <View style={styles.sheetGrabber} />
          <Text style={styles.sheetHeading} numberOfLines={1}>
            {project.title || 'Untitled'}
          </Text>

          {mode === 'menu' ? (
            <>
              <Pressable
                onPress={() => onPin(project)}
                style={({ pressed }) => [styles.sheetAction, pressed && styles.sheetActionPressed]}
              >
                <Ionicons name={pinned ? 'pin-outline' : 'pin'} size={22} color="#162e27" />
                <Text style={styles.sheetActionText}>
                  {pinned ? ui("Unpin","ピン留めを外す") : ui("Pin to top","ピン留めして上部に固定")}
                </Text>
              </Pressable>
              <View style={styles.sheetDivider} />
              <Pressable
                onPress={() => onRequestDelete(project)}
                style={({ pressed }) => [styles.sheetAction, pressed && styles.sheetActionPressed]}
              >
                <Ionicons name="trash-outline" size={22} color="#ff5a3d" />
                <Text style={[styles.sheetActionText, styles.sheetActionTextDanger]}>{ui("Delete","削除")}</Text>
              </Pressable>
            </>
          ) : (
            <>
              <Text style={styles.sheetConfirmBody}>
                {ui("Delete this chat.","このチャットを削除します。")}{'\n'}{ui("This cannot be undone.","この操作は取り消せません。")}</Text>
              <Pressable
                onPress={() => onConfirmDelete(project)}
                style={({ pressed }) => [styles.sheetPrimaryDanger, pressed && styles.buttonPressed]}
              >
                <Ionicons name="trash" size={18} color="#fff" />
                <Text style={styles.sheetPrimaryDangerText}>{ui("Delete chat","削除する")}</Text>
              </Pressable>
            </>
          )}

          <Pressable
            onPress={onClose}
            style={({ pressed }) => [styles.sheetCancel, pressed && styles.sheetActionPressed]}
          >
            <Text style={styles.sheetCancelText}>{ui("Cancel","キャンセル")}</Text>
          </Pressable>
        </View>
      </View>
    </Modal>
  );
}

// チャット一覧の「ダンが作業中」インジケーター。緑の点から波紋が広がり続ける
// （Webサイドバーの animate-ping 相当）。
function RunningDot({ style }: { style?: StyleProp<ViewStyle> }) {
  const anim = useRef(new Animated.Value(0)).current;
  useEffect(() => {
    const loop = Animated.loop(
      Animated.timing(anim, { toValue: 1, duration: 1200, useNativeDriver: true }),
    );
    loop.start();
    return () => loop.stop();
  }, [anim]);
  const ringScale = anim.interpolate({ inputRange: [0, 1], outputRange: [1, 2.4] });
  const ringOpacity = anim.interpolate({ inputRange: [0, 0.7, 1], outputRange: [0.7, 0.15, 0] });
  return (
    <View style={[styles.runningDotWrap, style]} pointerEvents="none">
      <Animated.View
        style={[styles.runningDotRing, { opacity: ringOpacity, transform: [{ scale: ringScale }] }]}
      />
      <View style={styles.runningDotCore} />
    </View>
  );
}

export default function App() {
  return (
    <SafeAreaProvider>
      <VoiceHost><AppMain /></VoiceHost>
      <RestartCover apiBase={API_BASE_URL} />
    </SafeAreaProvider>
  );
}

// Android reports a hidden keyboard as one whose top is the bottom of the visible area, which in edge-to-edge sits
// above the navigation bar, so KeyboardAvoidingView kept that bar's height as a gap under the composer after the
// keyboard closed (2026-10-24). Only let it shrink the screen while the keyboard is really up.
function useKeyboardShown() {
  const [shown, setShown] = useState(false);
  useEffect(() => {
    const show = Keyboard.addListener('keyboardDidShow', () => setShown(true));
    const hide = Keyboard.addListener('keyboardDidHide', () => setShown(false));
    return () => { show.remove(); hide.remove(); };
  }, []);
  return shown;
}

// エディターの全画面（帯を隠した edge-to-edge）では、Android は中の画面を縮めないので、入力欄がキーボードの下に
// 隠れる。キーボードの高さだけ下を空ける（2026-11-18）。
function useKeyboardHeight() {
  const [h, setH] = useState(0);
  useEffect(() => {
    const show = Keyboard.addListener('keyboardDidShow', (e) => setH(Math.max(0, e.endCoordinates?.height || 0)));
    const hide = Keyboard.addListener('keyboardDidHide', () => setH(0));
    return () => { show.remove(); hide.remove(); };
  }, []);
  return h;
}

function AppMain() {
  const language = useUiLanguage();
  const voice = useVoice();
  const voiceRef = useRef(voice);
  voiceRef.current = voice;
  const answeredSummonsRef = useRef<Set<string>>(new Set());
  // A physical shortcut opens the ordinary phone/headset call in the command center.
  // Consume the native request once, only in foreground. A normal app launch does nothing.
  useEffect(() => {
    if (Platform.OS !== 'android' || !NativeModules.DanVoiceCall?.takeVoiceShortcut) return;
    let busy = false;
    const take = async () => {
      if (AppState.currentState !== 'active' || busy) return;
      busy = true;
      try {
        const shortcut = await NativeModules.DanVoiceCall.takeVoiceShortcut();
        if (!shortcut) return;
        const [saved, room] = await Promise.all([
          SecureStore.getItemAsync(TOKEN_KEY), SecureStore.getItemAsync(HUB_KEY)]);
        if (AppState.currentState !== 'active') return;
        if (!saved || !room || !tokenFresh(saved)) {
          Alert.alert('ダンと話す', '一度Doneにログインしてから、もう一度「ダンと話す」を開いてください。');
          return;
        }
        voiceRef.current.start({roomId:room,chatTitle:'Done',apiBase:API_BASE_URL,token:saved},
          {preserveScreen: shortcut.preserveScreen === true});
      } finally { busy = false; }
    };
    const attempt = () => { void take().catch(() => Alert.alert('ダンと話す', '起動できませんでした。もう一度ボタンを押してください。')); };
    const event = DeviceEventEmitter.addListener('DanVoiceShortcut', attempt);
    const state = AppState.addEventListener('change', value => { if (value === 'active') attempt(); });
    attempt();
    return () => { event.remove(); state.remove(); };
  }, []);

  // Dan's calls for the owner ring on a channel of their own: an alarm-like sound that is heard with the screen away
  // (server: app/services/owner_summon.py sends channelId 'dan-summon'). A channel's sound is fixed once it exists.
  useEffect(() => {
    if (Platform.OS !== 'android') return;
    void Notifications.setNotificationChannelAsync('dan-summon', {
      name: 'ダンからの呼び出し',
      description: '振込の承認や認証コードなど、今すぐ応じないと作業が止まる時だけ鳴ります',
      importance: Notifications.AndroidImportance.MAX,
      sound: 'dan_ring.wav',
      vibrationPattern: [0, 600, 300, 600, 300, 600],
      lockscreenVisibility: Notifications.AndroidNotificationVisibility.PUBLIC,
      bypassDnd: true,
      audioAttributes: {usage: Notifications.AndroidAudioUsage.ALARM, contentType: Notifications.AndroidAudioContentType.SONIFICATION},
    }).catch(() => null);
  }, []);
  const [projectQuery, setProjectQuery] = useState('');
  const safeInsets = useSafeAreaInsets();
  const keyboardShown = useKeyboardShown();
  const keyboardHeight = useKeyboardHeight();
  const insets = {...safeInsets, top: voice.minimized ? 0 : safeInsets.top};
  const [auth, setAuth] = useState<AuthState>({ status: 'checking' });
  useEffect(() => { if (auth.status === 'signed_out') voice.stop(); }, [auth.status]);
  // Dan pin: keep the phone connected to it while the app runs; a single tap on the pin starts a conversation with
  // the command-center Dan (a tap during a call ends it natively via DanVoiceEnd).
  const pinTapRef = useRef<() => void>(() => {});
  const pinTapPendingRef = useRef(false);
  const hubSavedRef = useRef<string | null>(null);
  // The pin opened this screen to start a call. Start it at once with what this phone already holds (the saved token
  // and the command-center room), not after the session check and the room list: after the app sat in the
  // background, the first request took 11 s and the screen sat on 「読み込み中」 (2026-10-06).
  useEffect(() => {
    if (Platform.OS !== 'android' || !NativeModules.DanVoiceCall?.takePinTap) return;
    void (async () => {
      const tapped = await NativeModules.DanVoiceCall.takePinTap();
      console.info('DanStart pin tap at launch', tapped);
      if (!tapped) return;
      const [saved, hubRoom] = await Promise.all([SecureStore.getItemAsync(TOKEN_KEY), SecureStore.getItemAsync(HUB_KEY)]);
      if (saved && hubRoom && tokenFresh(saved)) {
        console.info('DanStart pin call from saved session');
        voice.start({roomId:hubRoom,chatTitle:'Done',apiBase:API_BASE_URL,token:saved,audioEndpoint:'pin'});
      } else pinTapPendingRef.current = true;   // started once signed in (below)
    })().catch(() => {});
  }, []);
  useEffect(() => {
    if (Platform.OS !== 'android' || auth.status !== 'signed_in' || !NativeModules.DanVoiceCall?.startPinLink) return;
    // The phone's own recording carries on after a restart when its switch is on (needs no Bluetooth permission).
    const resumeRecording = () => NativeModules.DanVoiceCall.resumePhoneRecording?.(API_BASE_URL);
    resumeRecording();
    const recordingState = AppState.addEventListener('change', state => {
      if (state === 'active') resumeRecording();
    });
    void (async () => {
      if (Number(Platform.Version) >= 31) {
        const granted = await PermissionsAndroid.requestMultiple([
          PermissionsAndroid.PERMISSIONS.BLUETOOTH_SCAN, PermissionsAndroid.PERMISSIONS.BLUETOOTH_CONNECT]);
        if (Object.values(granted).some(value => value !== PermissionsAndroid.RESULTS.GRANTED)) return;
      }
      NativeModules.DanVoiceCall.startPinLink(API_BASE_URL);
      // Once: Android's 「Done で ピン を管理」 dialog. Afterwards Android revives the link with the app killed.
      await NativeModules.DanVoiceCall.associatePin?.().catch(() => {});
    })().catch(() => {});
    const sub = DeviceEventEmitter.addListener('DanPinTap', () => pinTapRef.current());
    NativeModules.DanVoiceCall.pinScreen?.(true);
    // The pin opened this screen to start a call (tap or 「ヘイダン」 while the app was not running).
    void NativeModules.DanVoiceCall.takePinTap?.().then((tapped: boolean) => { console.info('DanStart pin tap taken', tapped); if (tapped) pinTapPendingRef.current = true; }).catch(() => {});
    return () => { recordingState.remove(); sub.remove(); NativeModules.DanVoiceCall.pinScreen?.(false); };
  }, [auth.status]);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [loginBusy, setLoginBusy] = useState(false);
  const [messages, setMessages] = useState<MessageResponse[]>([]);
  // 遡り読み込み（上端到達で before=最古 created_at を追加取得）。
  const hasMoreOlderRef = useRef(true);
  const isLoadingOlderRef = useRef(false);
  const [projects, setProjects] = useState<ProjectResponse[]>([]);
  const [currentProjectId, setCurrentProjectId] = useState<string | null>(null);
  const [currentProject, setCurrentProject] = useState<ProjectResponse | null>(null);
  const [draft, setDraft] = useState('');
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const [attachSheetOpen, setAttachSheetOpen] = useState(false);
  // チャットの上の段を増やさないため、成果物・並行作業はアプリバーの中の印にして、押すと重ねて開く。
  const [artifactSheetOpen, setArtifactSheetOpen] = useState(false);
  const [chatBarHeight, setChatBarHeight] = useState(0);
  const [loadingMessages, setLoadingMessages] = useState(false);
  // 押し込み同期で写しが最新と分かっている時は「最新の状態を取得中…」を出さない
  const [quietSync, setQuietSync] = useState(false);
  const [pullRefreshing, setPullRefreshing] = useState(false);
  // 最近の部屋の中身を裏で先に取っておく（初めて開く部屋でも待たない）。部屋 → 取った時の last_message_at。
  const prefetchedRoomsRef = useRef(new Map<string, string>());
  const [loadingProjects, setLoadingProjects] = useState(false);
  // この端末発のストリームが生きているプロジェクトの集合（部屋別）。
  // 以前は sending + streamingProjectId のグローバル単一ストリームで、
  // どこかの部屋がストリーミング中は他の全部屋の Send が塞がれていた
  // （ダンの長いターン中ずっと押せない＝「たまに送れない」の正体）。
  // 部屋単位にしたので、どの部屋からでも常に送信できる。
  const [streamingProjects, setStreamingProjects] = useState<string[]>([]);
  // 作業ラベルもプロジェクト別（部屋を切り替えても他室のラベルが混ざらない）。
  const [activityMap, setActivityMap] = useState<Record<string, string>>({});
  // 送信の連打ガード。以前は `sending` が兼ねていたが、追い連絡（ターン実行中の
  // 送信）を許可するために sending では弾けなくなった。
  const lastSendAtRef = useRef(0);
  // 実行中ストリームの停止ハンドル一式（Web版のキャンセルボタン相当）。
  // close: SSE接続を閉じる / clientMessageId: 取消対象メッセージID /
  // optimisticId: 画面上の楽観行 / draft: 入力欄へ復元するテキスト
  // 追い連絡で同時に複数のストリームが生きるため、clientMessageId をキーに
  // 全部持つ（単一スロットだと追い連絡が最初のストリームのハンドルを潰し、
  // 停止ボタンで最初のSSEが閉じられなくなる）。挿入順＝送信順。
  // 最近送ったメッセージの文と添付（送信ID → 内容）。キャンセルで取り消された時に、そのまま入力欄へ戻すため。
  // ストリームが終わった追い連絡も、後のキャンセルで取り消されうるので、ストリームとは別に1時間覚えておく。
  const sentInputsRef = useRef(new Map<string, { draft: string; attachments: PendingAttachment[]; at: number }>());
  // 停止の結果は戻らない: 取り消されたメッセージと止めた run は、停止の前に出たポーリングやフィードが遅れて届いても
  // 二度と出さない（以前は 停止→入力欄に戻る→数秒後に止める前の画面に戻る→また止まる、とちらついた, 2026-10-02）。
  const settledByStopRef = useRef({ messages: new Set<string>(), runs: new Set<string>(), stoppingRoom: '' });
  const activeStreamsRef = useRef(
    new Map<
      string,
      {
        close: () => void;
        clientMessageId: string;
        optimisticId: string;
        draft: string;
        roomId: string;
        projectId: string;
      }
    >(),
  );
  // プロジェクト別の同時送信フロー数。その部屋の最後の1本が終わった時だけ
  // その部屋のストリーミング状態を解除する（「最初の送信だけが所有」方式は、
  // 最初のフローが固まると追い連絡が正常終了しても解除されなかった）。
  const inFlightSendsRef = useRef(new Map<string, number>());
  // キャンセル世代（プロジェクト別）。その部屋の停止ボタン（や復帰ウォッチ
  // ドッグの強制解除）が押されるたびに進む。各送信フローは開始時の世代を
  // 覚えておき、世代がずれていたら「自分より後にこの部屋のキャンセルが
  // 走った」＝reconcile も送信状態の解除も触らない（キャンセル側がその部屋を
  // リセット済み。二重解除すると、その間に始まった新しい送信を巻き添えで消す）。
  // 部屋別なのは、部屋Aの停止が部屋Bのフローの後始末を放棄させないため。
  const cancelGenRef = useRef(new Map<string, number>());
  const genOf = (pid: string) => cancelGenRef.current.get(pid) ?? 0;
  // 部屋の作業ラベルを更新（null で消去）。
  const setProjectActivity = useCallback((pid: string, label: string | null) => {
    setActivityMap((current) => {
      if (label === null) {
        if (!(pid in current)) return current;
        const next = { ...current };
        delete next[pid];
        return next;
      }
      if (current[pid] === label) return current;
      return { ...current, [pid]: label };
    });
  }, []);
  // 部屋の送信フローを1本確保 / 返却。最後の1本が返った時だけその部屋の
  // ストリーミング状態と作業ラベルを畳む。
  const acquireSendSlot = useCallback((pid: string) => {
    inFlightSendsRef.current.set(pid, (inFlightSendsRef.current.get(pid) ?? 0) + 1);
    setStreamingProjects((current) => (current.includes(pid) ? current : [...current, pid]));
  }, []);
  const dropStreamingProject = useCallback(
    (pid: string) => {
      inFlightSendsRef.current.delete(pid);
      setStreamingProjects((current) => current.filter((id) => id !== pid));
      setProjectActivity(pid, null);
    },
    [setProjectActivity],
  );
  // 制作エディタのタイムライン参照（Web版の入力欄と同じ）。選択して送ると
  // 「このタイムラインを編集して」の対象として指示に添付される。
  const [timelineRefs, setTimelineRefs] = useState<{ content_id: string; title: string }[]>([]);
  const [timelineChoices, setTimelineChoices] = useState<
    { content_id: string; title: string; updated_at?: string }[] | null
  >(null);
  const [timelineSheetOpen, setTimelineSheetOpen] = useState(false);
  const [timelineLoading, setTimelineLoading] = useState(false);
  // process イベント起点の pollRun 再取得のスロットル（連発防止）。
  const lastProcessPollAtRef = useRef(0);
  // 添付アップロード中フラグ。大きい動画は数十秒かかるので、この間も必ずライブ表示
  // （「アップロード中...」スピナー）を出して「固まった/失敗した」と誤解させない。
  // アプリ内で再生中の動画URL（expo-video のネイティブプレイヤーで全画面再生）。
  const [playingVideo, setPlayingVideo] = useState<string | null>(null);
  const [selectedMediaKind,setSelectedMediaKind]=useState<GalleryItem['kind']>('video');
  const openChatMedia=useCallback((url:string,kind:GalleryItem['kind']='video')=>{setSelectedMediaKind(kind);setPlayingVideo(url)},[]);
  // アップロード中の楽観メッセージと進捗（0..1）。動画の上に円形リングで表示する。
  const [attachmentError, setAttachmentError] = useState<string | null>(null);
  const [uploadProgress, setUploadProgress] = useState<{ id: string; value: number } | null>(null);
  // Live in-progress turn, reconstructed FROM THE SERVER (current-run +
  // execution-events) so it survives navigating away/back and SSE drops — like
  // the web chat. The SSE stream only triggers an immediate refetch for low
  // latency; the rendered timeline always comes from these two values.
  const [currentRun, setCurrentRun] = useState<AgentRun | null>(null);
  const [runEvents, setRunEvents] = useState<ExecutionEvent[]>([]);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [screen, setScreen] = useState<'projects' | 'chat' | 'artifact' | 'pinebudsReading' | 'settings' | 'collab' | 'collabChat'>('projects');
  // コラボ（外部クライアント窓口）: 開いている部屋
  const [dashboardTab, setDashboardTab] = useState<'home'|'projects'|'collab'>('home');
  const [collabRoom, setCollabRoom] = useState<{ id: string; title?: string } | null>(null);
  const [artifacts, setArtifacts] = useState<ChatArtifactResponse[]>([]);
  const [loadingArtifacts, setLoadingArtifacts] = useState(false);
  const [artifactView, setArtifactView] = useState<{ title: string; url: string; shown?: string; editor?: boolean; homeVoice?: boolean; fromCollab?: boolean } | null>(null);
  const [notificationStatus, setNotificationStatus] = useState('Off');
  const [smsForwardingStatus, setSmsForwardingStatus] = useState('Off');
  // SMS も全部ダンに読ませるか（本人が選ぶ。オフが既定）
  const [allSms, setAllSms] = useState(false);
  const [phoneRecord, setPhoneRecord] = useState(false);   // 設定「スマホで記録」(DanPhoneLifelog)
  // In-chat keyword search (find past messages across full history).
  const [searchOpen, setSearchOpen] = useState(false);

  const [searchQuery, setSearchQuery] = useState('');
  const [searchResults, setSearchResults] = useState<MessageResponse[] | null>(null);
  const [searchLoading, setSearchLoading] = useState(false);
  const [highlightId, setHighlightId] = useState<string | null>(null);
  const [pendingJumpId, setPendingJumpId] = useState<string | null>(null);
  // Long-press action sheet for a chat list item. `mode` lets the same
  // sheet host both the primary menu and the secondary "really delete?"
  // confirm without spawning a second modal.
  const [actionSheet, setActionSheet] = useState<{
    project: ProjectResponse;
    mode: 'menu' | 'confirm-delete';
  } | null>(null);
  // メッセージ長押し→「テキストを選択」モーダルの本文。反転FlatListの外で
  // 選択させる（吹き出し内の直接選択はAndroidで初回長押しが暴発するため）。
  const listRef = useRef<FlatList<ChatListItem>>(null);
  const listOffsetRef = useRef(0);
  const keepInPlace = useCallback((moved: number) => {
    // moved: 見出しが動いた量（上へ逃げたら負）。下から積む一覧では位置を増やすと中身が下へ動くので、その分戻す。
    const offset = Math.max(0, listOffsetRef.current - moved);
    listOffsetRef.current = offset;
    listRef.current?.scrollToOffset({ offset, animated: false });
  }, []);
  // Live-tracking ref for the notification listener (which we don't want to
  // re-subscribe on every project switch).
  const currentProjectIdRef = useRef<string | null>(null);
  useEffect(() => {
    currentProjectIdRef.current = currentProjectId;
  }, [currentProjectId]);
  // ---- チャットごとの入力下書き退避・復元 ----
  // AppMain は再マウントされず draft は1つだけなので、そのままだと
  // 「書きかけの文が別のチャットにそのまま持ち越される」。切替時に
  // プロジェクト単位で退避し、戻ってきた時に復元する。
  // - 即時性: メモリ上の draftCacheRef（切替のたび同期更新）
  // - 永続性: SecureStore（アプリ強制終了・再起動後も残す。書込は400ms
  //   デバウンス。encrypted prefs への毎キー書込を避ける）
  const draftCacheRef = useRef<Record<string, string>>({});
  // いま draft state がどのプロジェクトの文章かを示す。切替直後の1コミットは
  // draft がまだ前のチャットの文章なので、これで照合しないと保存効果が
  // 新しいチャットのキャッシュを前の文章で汚染する。
  const draftProjectRef = useRef<string | null>(null);
  // ⚠️ この保存効果は下の復元効果より先に宣言すること。逆にすると切替コミットで
  // 復元効果が先に draftProjectRef を新IDへ進め、直後に走る保存効果が
  // 「前のチャットの draft」を新しいチャットのキーに保存してしまう。
  useEffect(() => {
    const pid = draftProjectRef.current;
    if (!pid || pid !== currentProjectId) return;
    draftCacheRef.current[pid] = draft;
    const timer = setTimeout(() => {
      if (draft) SecureStore.setItemAsync(draftStoreKey(pid), draft).catch(() => null);
      else SecureStore.deleteItemAsync(draftStoreKey(pid)).catch(() => null);
    }, 400);
    return () => clearTimeout(timer);
  }, [draft, currentProjectId]);
  useEffect(() => {
    if (!currentProjectId || draftProjectRef.current === currentProjectId) return;
    draftProjectRef.current = currentProjectId;
    const cached = draftCacheRef.current[currentProjectId];
    setDraft(cached ?? '');
    if (cached === undefined) {
      // このセッションで初めて開くチャットだけ永続ストアを読む
      SecureStore.getItemAsync(draftStoreKey(currentProjectId))
        .then((saved) => {
          if (!saved || draftProjectRef.current !== currentProjectId) return;
          draftCacheRef.current[currentProjectId] = saved;
          setDraft((d) => (d ? d : saved));
        })
        .catch(() => null);
    }
  }, [currentProjectId]);
  // 一覧の最新スナップショット（loadProjectMessages が room_id を即参照する
  // ためのref。stateを直接依存に入れると関数の同一性が毎回変わり、これを
  // 依存に持つ通知リスナー等が再購読を繰り返すため）。
  const projectsRef = useRef<ProjectResponse[]>([]);
  useEffect(() => {
    projectsRef.current = projects;
  }, [projects]);
  // 部屋ごとのメッセージキャッシュ（画面＝実体の即表示用）。開いた瞬間は
  // ここから描き、裏で最新を取得して差し替える。SSEで直接挿入された分も
  // 下のミラー効果で常に取り込まれる。
  const messagesCacheRef = useRef<Record<string, MessageResponse[]>>({});
  // プロジェクトごとのライブ実行キャッシュ（run + 作業ログ）。作業中の部屋を
  // 開いた瞬間に前回ポーリングの内容を即描画するため（メッセージキャッシュと
  // 同じ「画面＝実体の即表示」の発想）。run が終わったら消す。
  const runCacheRef = useRef<Record<string, { run: AgentRun; events: ExecutionEvent[] }>>({});
  useEffect(() => {
    const roomId = currentProject?.room_id;
    if (roomId && messages.length > 0) {
      messagesCacheRef.current[roomId] = messages;
    }
  }, [messages, currentProject?.room_id]);
  // タイムライン参照は部屋ごとの概念なので、部屋を移動したら選択と一覧
  // キャッシュを捨てる（前の部屋のタイムラインを誤って添付しない）。
  useEffect(() => {
    setTimelineRefs([]);
    setTimelineChoices(null);
    setTimelineSheetOpen(false);
  }, [currentProjectId]);
  // Tracks which screen is showing, so background→foreground logic can tell
  // "user is actually viewing this chat" from "user is on the chat list".
  const screenRef = useRef<'projects' | 'chat' | 'artifact' | 'pinebudsReading' | 'settings' | 'collab' | 'collabChat'>('projects');
  useEffect(() => {
    screenRef.current = screen;
  }, [screen]);
  // When the app is cold-started by tapping a push, the project id to open is
  // captured here BEFORE loadInitialData runs. loadInitialData honours it and
  // jumps straight to that chat instead of resetting to the projects list —
  // otherwise the two race and the "back to projects" reset wins, leaving the
  // tapped chat unopened.
  const pendingLaunchProjectRef = useRef<string | null>(null);
  // Last message id we've already marked read in the open chat — so the chat
  // poll only POSTs /read when something new actually arrives, not every tick.
  const lastSyncedMsgIdRef = useRef<string | null>(null);

  const token = auth.status === 'signed_in' ? auth.token : undefined;
  const collabRequest = useCallback((endpoint: string, options?: RequestInit) => apiRequest<any>(endpoint, options ?? {}, token), [token]);
  const user = auth.status === 'signed_in' ? auth.user : undefined;
  // The pin's always-on recording uploads with the signed-in session (DanPinLifelog); hand over each fresh token.
  useEffect(() => { if (token && Platform.OS === 'android') NativeModules.DanVoiceCall?.pinToken?.(token); }, [token]);

  // apiRequest のセッションハンドラ登録。リフレッシュ成功時は新トークンを
  // 状態へ反映し、失敗時（=本当のセッション切れ）はエラーアラート無しで
  // 即ログイン画面へ切り替える。従来はエラーメッセージが出るだけで、
  // アプリを再起動しないとログイン画面が出なかった。
  useEffect(() => {
    onTokenRefreshed = (newToken: string) => {
      setAuth((prev) => (prev.status === 'signed_in' ? { ...prev, token: newToken } : prev));
    };
    onAuthFailure = () => {
      void SecureStore.deleteItemAsync(TOKEN_KEY).catch(() => null);
      void SecureStore.deleteItemAsync(REFRESH_TOKEN_KEY).catch(() => null);
      setAuth((prev) => (prev.status === 'signed_in' ? { status: 'signed_out' } : prev));
    };
    return () => {
      onTokenRefreshed = null;
      onAuthFailure = null;
    };
  }, []);

  useEffect(() => {
    if (Platform.OS === 'android' && DanSmsForwarder?.isAllSms) void DanSmsForwarder.isAllSms().then(setAllSms).catch(() => undefined);
  }, [smsForwardingStatus]);
  useEffect(() => {
    if (Platform.OS === 'android' && NativeModules.DanVoiceCall?.isPhoneRecording) void NativeModules.DanVoiceCall.isPhoneRecording().then(setPhoneRecord).catch(() => undefined);
  }, []);

  useEffect(() => {
    if (!token || Platform.OS !== 'android' || !DanSmsForwarder) {
      setSmsForwardingStatus('Off');
      return;
    }
    void Promise.all([
      apiRequest<{ enabled: boolean }>('/otp/apk/status', {}, token),
      DanSmsForwarder.isEnabled(),
    ])
      .then(async ([server, localEnabled]) => {
        if (server.enabled && !localEnabled) {
          // Server-side intent is ON but this install lost its local config
          // (reinstall / cleared data / failed logout) — the forwarder would
          // stay silently dead while the server reports it enabled. Self-heal
          // when the SMS permission is already granted; never prompt on launch.
          const granted = await PermissionsAndroid.check(
            PermissionsAndroid.PERMISSIONS.RECEIVE_SMS,
          );
          if (granted) {
            const registration = await apiRequest<{ device_token: string }>(
              '/otp/apk/register',
              {
                method: 'POST',
                body: JSON.stringify({ device_name: Device.modelName || 'Android device' }),
              },
              token,
            );
            await DanSmsForwarder.configure(API_BASE_URL, registration.device_token);
            setSmsForwardingStatus('On');
            return;
          }
        }
        setSmsForwardingStatus(server.enabled && localEnabled ? 'On' : 'Off');
      })
      .catch(() => setSmsForwardingStatus('Off'));
  }, [token]);

  // Turns that already arrived as saved ai_messages — their live event groups
  // must not render twice.
  const savedTurnIds = useMemo(() => collectSavedTurnIds(messages), [messages]);

  // 現在開いている部屋が、この端末発のストリーミング中か（部屋別）。
  const streamingHere = !!currentProject && streamingProjects.includes(currentProject.id);
  // 現在の部屋の作業ラベル。部屋別 Map から引くので、部屋を切り替えても
  // 他室のストリームのラベルが混ざらない。
  const activity = (currentProject && activityMap[currentProject.id]) || '';

  // Live in-progress turn for the OPEN chat, rebuilt from the server poll. Shows
  // whenever this chat's run is "running" — independent of the SSE stream — so
  // it persists across navigating away and back, and across SSE drops.
  const liveRunActive =
    !!currentRun &&
    currentRun.state === 'running' &&
    currentRun.project_id === currentProject?.id;
  // 本人のメッセージ（届いたもの）の時刻: 作業ログはこれをまたいで1つの吹き出しにしない。
  const humanTimes = useMemo(
    () => messages.filter((m) => m.sender_type === 'human' && !m.pending).map((m) => new Date(m.created_at).getTime() || 0),
    [messages],
  );
  const liveTurnGroups = useMemo(
    () => groupLiveTurns({ liveRunActive, currentRun, runEvents, savedTurnIds, humanTimes }),
    [liveRunActive, currentRun, runEvents, savedTurnIds, humanTimes],
  );
  // Show the live bubble when the server says this chat's run is active, OR
  // (for instant feedback) right after sending here before the first poll lands.
  // The instant-feedback part stops as soon as the run is known to be finished,
  // so the bubble doesn't linger next to the final answer.
  const showLiveTurn =
    liveRunActive ||
    // 送信した瞬間に出す（PC の warmupMode 相当の即時フィードバック）。前回ターンの
    // 完了済み currentRun が残っていても instant 経路をブロックしないよう、currentRun の
    // 状態では絞らない（これが「送信後すぐ出ず数秒遅れる」原因だった）。streamingHere は
    // この部屋の送信フローの決着で false になる＝ターン完了でこの経路は自然に閉じる。
    (streamingHere && !uploadProgress);

  // チャットの行リスト。保存済みメッセージとライブのターン吹き出しを「実際に
  // 起きた時刻」で1本のタイムラインに混ぜる。これにより、ダン作業中に送った
  // 追い連絡は「それまでの作業の下＝最新位置」に出て、読み込まれた後の作業は
  // その下に続く — 完了後に保存される並びと常に同じ時系列になる。
  const chatListItems = useMemo<ChatListItem[]>(
    () =>
      buildChatListItems({
        messages: messages.filter((m) => !settledByStopRef.current.messages.has(m.id)),
        liveTurnGroups,
        showLiveTurn,
        projectId: currentProject?.id,
      }),
    [messages, liveTurnGroups, showLiveTurn, currentProject?.id],
  );
  useEffect(() => {
    if (!token || projects.length === 0) return;
    const recent = [...projects]
      .filter((p) => p.room_id)
      .sort((a, b) => (b.last_message_at || '').localeCompare(a.last_message_at || ''))
      .slice(0, 8)
      .filter((p) => prefetchedRoomsRef.current.get(p.room_id!) !== (p.last_message_at || ''));
    if (recent.length === 0) return;
    let stopped = false;
    const timer = setTimeout(() => {
      void (async () => {
        for (const p of recent) {
          if (stopped) return;
          const roomId = p.room_id!;
          if (currentProjectIdRef.current === p.id) continue;   // 開いている部屋は部屋側が取る
          try {
            const data = await apiRequest<MessagesListResponse>(`/chat/rooms/${roomId}/messages?limit=${CHAT_INITIAL_FETCH_LIMIT}`, {}, token);
            const rows = data.messages ?? [];
            messagesCacheRef.current[roomId] = rows;
            deviceCache.write(`room-${roomId}`, rows);
            prefetchedRoomsRef.current.set(roomId, p.last_message_at || '');
          } catch {
            /* 取れなければ開いた時に取る */
          }
        }
      })();
    }, 1500);
    return () => { stopped = true; clearTimeout(timer); };
  }, [token, projects]);

  // アプリの新しい版の［更新する］（ホームとチャットの上に出す。app-update.tsx）
  const appUpdate = useAppUpdate(API_BASE_URL, token ?? null);

  // 3つの点の横に出す「いまダンがしていること」（宣言・作業の一歩）。送ったこの端末ではストリームの最新、
  // それ以外は記録の最新の一歩。
  const typingLabel = useMemo(() => {
    // 作業の一覧を出さない時は、作業の記録に添えた平易な1行（道具の名前やコマンドは出さない）
    if (!SHOW_WORK) return liveLineOf(liveTurnGroups.flatMap((g) => g.live));
    if (activity && activity !== 'Thinking...') return activity;
    const last = liveTurnGroups[liveTurnGroups.length - 1]?.blocks.slice(-1)[0];
    if (!last) return '';
    return last.type === 'tool' ? last.label || '' : (last as { text?: string }).text || '';
  }, [activity, liveTurnGroups]);

  // 部品（選択ボタン・入力欄）の答えの経路: PC と同じ（本人の発言として送り、照合情報 answer_to と送信 ID を付ける。
  // 答えたかは部屋の記録の、本人の保存済み発言の照合情報で見る）。chat-shapes.tsx の useAnswerSend がこれを使う
  const ownerId = user?.id ?? null;
  const shapeUtterances = useMemo<UserUtterance[]>(
    () => (ownerId ? messages : [])
      .filter((m) => m.sender_type === 'human' && !m.pending && (!m.sender_id || m.sender_id === ownerId) && (m.content || '').trim())
      .map((m) => ({ id: m.id, text: m.content || '', at: Date.parse(m.created_at) || 0, answerTo: readAnswerTo(m.ai_context) })),
    [messages, ownerId],
  );
  const handleSendRef = useRef<(text?: string, answer?: ShapeAnswerSend) => Promise<void>>(async () => {});
  const handleOpenMessageUrlRef = useRef<(url: string) => void>(() => {});
  const shapeRoomId = currentProject?.room_id ?? null;
  const shapeRoom = useMemo<ShapeRoom>(() => ({
    utterances: shapeUtterances,
    ownerId,
    roomId: shapeRoomId,
    submit: (text, answerTo, id, opts) => new Promise((resolve, reject) => {
      void handleSendRef.current(text, {
        answerTo, id, background: opts?.background, onEnded: opts?.onEnded,
        onSaved: (msg, reply) => resolve({ id: msg.id, ...(reply ?? {}) }),
        onFailed: (why) => reject(new Error(why === 'unknown' ? SEND_UNKNOWN : why)),
      });
    }),
    askSaved: async (id) => {
      if (!shapeRoomId || !token) throw new Error('部屋が分かりません');
      const r = await apiRequest<{ saved: boolean; message?: MessageResponse; started?: boolean | null; start?: string | null }>(
        `/chat/rooms/${shapeRoomId}/messages/${encodeURIComponent(id)}/saved`, {}, token);
      if (r && r.saved === true && r.message) {
        const row = r.message;
        setMessages((current) => upsertMessage(current, row));
        return { saved: true, started: r.started, start: r.start };
      }
      if (r && r.saved === false) return { saved: false };
      throw new Error('保存されたか分かりません');
    },
    openUrl: (url) => handleOpenMessageUrlRef.current(url),
    siteUrl: (path) => `${API_BASE_URL}${path}`,
  }), [shapeUtterances, ownerId, shapeRoomId, token]);

  // コラボ窓口の未読（サーバー判定 unread_count の合計）。👥ボタンのバッジと
  // アプリアイコンのバッジに合算する。開いている窓口は既読扱い。
  const [collabUnreadByRoom, setCollabUnreadByRoom] = useState<Record<string, number>>({});
  const collabUnreadTotal = useMemo(
    () =>
      Object.entries(collabUnreadByRoom).reduce((total, [id, n]) => {
        if (screen === 'collabChat' && collabRoom?.id === id) return total;
        return total + n;
      }, 0),
    [collabUnreadByRoom, screen, collabRoom?.id],
  );
  const unreadTotal = useMemo(
    () =>
      projects.reduce((total, project) => {
        // The chat you're currently viewing is read by definition — a reply that
        // arrives while you're looking at it must not light up the badge.
        if (screen === 'chat' && project.id === currentProject?.id) return total;
        return total + (project.unread_count || 0);
      }, 0) + collabUnreadTotal,
    [projects, screen, currentProject?.id, collabUnreadTotal],
  );

  const headerTitle = currentProject?.title || 'DAN';
  const requestRoomModel = useCallback(
    (path: string, init?: RequestInit) => apiRequest<RoomModel>(path, init, token ?? undefined),
    [token],
  );

  const markProjectReadLocally = useCallback((projectId: string) => {
    setProjects((current) =>
      current.map((project) =>
        project.id === projectId ? { ...project, unread_count: 0 } : project,
      ),
    );
  }, []);

  // Clear any OS-tray push notifications that belong to this project so the
  // app-icon badge (which on Android reflects tray entries) drops as soon as
  // the user reads the room — without having to tap the push in the
  // notification center.
  const dismissNotificationsForProject = useCallback(async (projectId: string) => {
    try {
      const presented = await Notifications.getPresentedNotificationsAsync();
      for (const n of presented) {
        const url = n.request.content.data?.url;
        if (typeof url === 'string' && url.includes(`/chat/${projectId}`)) {
          await Notifications.dismissNotificationAsync(n.request.identifier);
        }
      }
    } catch {
      // best-effort; ignore
    }
  }, []);

  // コラボ未読の取得: ログイン中、画面が切り替わった時＋30秒毎（窓口を読んで戻った時に即消える）
  useEffect(() => {
    if (!token) return;
    let alive = true;
    const load = () => {
      apiRequest<{ rooms: CollabRoomSummary[] }>('/collab/rooms', {}, token)
        .then((d) => {
          if (!alive) return;
          const next: Record<string, number> = {};
          for (const r of d.rooms ?? []) if ((r.unread_count ?? 0) > 0) next[r.id] = r.unread_count ?? 0;
          setCollabUnreadByRoom(next);
        })
        .catch(() => {});
    };
    load();
    const t = setInterval(load, 30_000);
    return () => { alive = false; clearInterval(t); };
  }, [token, screen]);

  const syncNotificationBadge = useCallback(async (count: number) => {
    await Notifications.setBadgeCountAsync(count).catch(() => null);
    if (count === 0) {
      await Notifications.dismissAllNotificationsAsync().catch(() => null);
    }
  }, []);

  // 同時に呼ばれた一覧取得は1本にまとめる（起動時に boot と AppState('active') の両方から
  // 呼ばれて2回取っていた）。進行中があればその Promise を返す。
  const projectsInFlightRef = useRef<Promise<ProjectResponse[]> | null>(null);
  const refreshProjects = useCallback(async (activeToken: string) => {
    if (projectsInFlightRef.current) return projectsInFlightRef.current;
    const run = (async () => {
    const startedAt = Date.now();
    // 起動直後は端末内の写しを先に描く（通信を待たせない）。一覧が既にあれば触らない。
    if (projectsRef.current.length === 0) {
      const cached = await deviceCache.read<ProjectResponse[]>('projects');
      if (cached && cached.length && projectsRef.current.length === 0) {
        setProjects(cached);
        perfLog('projects-visible-cached', Date.now() - startedAt, { count: cached.length }, activeToken);
      }
    }
    setLoadingProjects(true);
    try {
      const data = await apiRequest<ProjectListResponse>('/projects', {}, activeToken);
      const list = data.projects ?? [];
      setProjects(list);
      deviceCache.write('projects', list);
      perfLog('projects-visible-net', Date.now() - startedAt, { count: list.length }, activeToken);
      return list;
    } finally {
      setLoadingProjects(false);
    }
    })();
    projectsInFlightRef.current = run;
    try {
      return await run;
    } finally {
      projectsInFlightRef.current = null;
    }
  }, []);

  const refreshArtifacts = useCallback(async (activeToken: string, projectId: string) => {
    setLoadingArtifacts(true);
    try {
      const data = await apiRequest<ChatArtifactResponse[]>(
        `/chat-artifact?project_id=${encodeURIComponent(projectId)}`,
        {},
        activeToken,
      );
      setArtifacts(data ?? []);
      return data ?? [];
    } catch {
      setArtifacts([]);
      return [];
    } finally {
      setLoadingArtifacts(false);
    }
  }, []);

  // Pull the live in-progress run + its steps from the server for a project.
  // Mirrors the web chat's current-run / execution-events polling so the live
  // timeline can be reconstructed even after navigating away (SSE-independent).
  //
  // pollRun は2.5sの定期実行に加えて process イベントでも呼ばれ、複数の
  // リクエストが同時に飛ぶ。レスポンスは順不同で返るので、何も守らないと
  // 「完了を見た直後に古い running スナップショットが届いてライブ表示が
  // 復活→次のポーリングでまた消える」という、回答が出る瞬間のちらつきになる。
  // 対策: 後から開始したリクエストが結果を適用済みなら、古いリクエストの
  // 結果は捨てる（applied = 適用済みリクエストの開始順）。
  const pollRunSeqRef = useRef({ issued: 0, applied: 0, running: false });
  const pollRun = useCallback(async (activeToken: string, projectId: string) => {
    const guard = pollRunSeqRef.current;
    const seq = ++guard.issued;
    // 開いているチャットが変わっていたら、前のチャット宛の結果は適用しない
    // （プロジェクト切替時の setCurrentRun(null) リセットを上書きしないため）。
    const stale = () =>
      seq < guard.applied || currentProjectIdRef.current !== projectId || settledByStopRef.current.stoppingRoom === projectId;
    try {
      // 実行中と分かっている（直前ポーリング or 一覧の has_active_run）なら
      // current-run と execution-events を並列に取り、作業ログの表示を
      // 1往復ぶん早める。アイドル中は従来どおり current-run だけ（2.5秒ごとの
      // ポーリングなので、無駄な2本目を毎回投げない）。
      const expectRunning =
        guard.running ||
        !!projectsRef.current.find((p) => p.id === projectId)?.has_active_run;
      const eventsPromise = expectRunning
        ? apiRequest<ExecutionEvent[]>(
            `/projects/${projectId}/execution-events?limit=200`,
            {},
            activeToken,
          ).catch(() => null)
        : null;
      const run = await apiRequest<AgentRun>(`/projects/${projectId}/current-run`, {}, activeToken);
      if (stale()) return;
      guard.applied = seq;
      if (run && settledByStopRef.current.runs.has(run.id) && run.state === 'running') {
        // 止めた run が、止まり切る前の状態で返ってきた: 動いていない扱い（停止は本人の操作が正）
        guard.running = false;
        setCurrentRun(null);
        setRunEvents([]);
        return;
      }
      guard.running = !!run && run.state === 'running';
      setCurrentRun(run);
      if (run && run.state === 'running') {
        const events = await (eventsPromise ??
          apiRequest<ExecutionEvent[]>(
            `/projects/${projectId}/execution-events?limit=200`,
            {},
            activeToken,
          ).catch(() => null));
        if (stale()) return;
        guard.applied = seq;
        // 一時的な取得失敗（null）ではクリアしない。成功時もイベントは増える
        // 方向にだけマージし、limit やレスポンス順による欠けが吹き出しの
        // 消失・位置ジャンプにならないようにする。
        if (events) {
          setRunEvents((prev) => mergeRunEvents(prev, events, run.id));
          // 部屋を出て戻った時に即描画するためのキャッシュ（開き直しの
          // 「数秒間ダンが止まって見える」対策の一部）。
          runCacheRef.current[projectId] = { run, events };
        }
      } else {
        setRunEvents([]);
        delete runCacheRef.current[projectId];
      }
    } catch {
      if (stale()) return;
      guard.applied = seq;
      guard.running = false;
      // 404 = no run for this project (the common idle case).
      setCurrentRun(null);
      setRunEvents([]);
      delete runCacheRef.current[projectId];
    }
  }, []);

  const loadOlderMessages = useCallback(() => {
    const roomId = currentProject?.room_id;
    if (!roomId || !token || !hasMoreOlderRef.current || isLoadingOlderRef.current) return;
    const oldest = messages
      .filter((m) => !m.pending && m.room_id === roomId)
      .reduce<MessageResponse | null>((a, b) => (!a || b.created_at < a.created_at ? b : a), null);
    if (!oldest) return;
    isLoadingOlderRef.current = true;
    apiRequest<MessagesListResponse>(
      `/chat/rooms/${roomId}/messages?limit=${CHAT_OLDER_FETCH_LIMIT}&before=${encodeURIComponent(oldest.created_at)}`,
      {},
      token,
    )
      .then((data) => {
        const older = data?.messages ?? [];
        if (older.length < CHAT_OLDER_FETCH_LIMIT) hasMoreOlderRef.current = false;
        if (older.length === 0 || currentProjectIdRef.current !== currentProject?.id) return;
        setMessages((current) => {
          const have = new Set(current.map((m) => m.id));
          const add = older.filter((m) => !have.has(m.id));
          return add.length ? [...current, ...add] : current;
        });
      })
      .catch(() => null)
      .finally(() => {
        isLoadingOlderRef.current = false;
      });
  }, [currentProject?.id, currentProject?.room_id, messages, token]);

  const loadProjectMessages = useCallback(
    async (activeToken: string, projectId: string) => {
      // 【画面＝実体・直列の解消】従来は「プロジェクト詳細→メッセージ→既読」
      // の直列3往復（トンネル経由で各0.5〜1秒）で、その間は前回表示の古い
      // 状態が残っていた。一覧が既に room_id を持っているので:
      // ① 開いた瞬間に一覧キャッシュでプロジェクトを確定し、部屋ごとの
      //    メッセージキャッシュを即表示（無ければ空＝前の部屋の残像を出さない）
      // ② メッセージ取得を即時開始（詳細取得は並行・待たない）
      // ③ 既読送信も待たない
      const known = projectsRef.current.find((p) => p.id === projectId) || null;
      const knownRoom = known?.room_id || null;
      if (known) {
        setCurrentProject(known);
      }
      // 一覧に無い部屋（通知からのコールド起動など）でも即 ID を確定する。
      // pollRun のポーリング効果はこの ID で起動するので、詳細取得の1往復を
      // 待たずにライブ実行状態の取得が始まる。
      setCurrentProjectId(projectId);
      // 開いた瞬間に対象の部屋のキャッシュを描く。部屋が未知なら空にする
      // （前に見ていた部屋のメッセージを新しい部屋に残像として出さない）。
      setMessages(knownRoom ? messagesCacheRef.current[knownRoom] ?? [] : []);
      if (knownRoom && !(messagesCacheRef.current[knownRoom]?.length)) {
        // メモリに無ければ端末内の写しを描く（アプリ再起動後の初回オープン対策）
        void deviceCache.read<MessageResponse[]>(`room-${knownRoom}`).then((cached) => {
          if (!cached?.length || currentProjectIdRef.current !== projectId) return;
          setMessages((current) => (current.length ? current : cached));
          messagesCacheRef.current[knownRoom] = messagesCacheRef.current[knownRoom]?.length
            ? messagesCacheRef.current[knownRoom]
            : cached;
        });
      }
      SecureStore.setItemAsync(PROJECT_KEY, projectId).catch(() => null);
      const openStartedAt = Date.now();
      setQuietSync(feedRef.current.fresh);
      setLoadingMessages(true);
      try {
        let roomId = knownRoom;
        if (!roomId) {
          // 一覧に無い部屋（通知起動・新規作成直後など）だけ詳細を待つ
          const project = await apiRequest<ProjectResponse>(`/projects/${projectId}`, {}, activeToken);
          if (currentProjectIdRef.current === projectId) {
            setCurrentProject((cur) => (cur?.id === project.id ? { ...project, unread_count: cur.unread_count } : project));
            setCurrentProjectId(project.id);
          }
          if (!project.room_id) {
            setMessages([]);
            return project;
          }
          roomId = project.room_id;
        }

        // 部屋を開く一式（詳細・メッセージ・成果物・実行状態・作業イベント）を
        // 1往復で取る。従来は 4〜5 本（各 0.5〜1 秒、トンネル経由）を投げていた。
        const data = await apiRequest<RoomOpenResponse>(
          `/chat/rooms/${roomId}/open?project_id=${encodeURIComponent(projectId)}&limit=${CHAT_INITIAL_FETCH_LIMIT}`,
          {},
          activeToken,
        );
        const fetched = data.messages ?? [];
        // 初回応答が上限未満なら、それより古い行はサーバーに無い。
        hasMoreOlderRef.current = fetched.length >= CHAT_INITIAL_FETCH_LIMIT;
        perfLog('room-open-net', Date.now() - openStartedAt, { messages: fetched.length, server: data.timings_ms ?? null }, activeToken);
        requestAnimationFrame(() => perfLog('room-open-visible', Date.now() - openStartedAt, { messages: fetched.length, cached: !!(knownRoom && messagesCacheRef.current[knownRoom]?.length) }, activeToken));
        // 取得中に別の部屋へ移動していたら適用しない（残像・取り違え防止）
        if (currentProjectIdRef.current === projectId) {
          const fetchedRoomId = roomId;
          setMessages((current) => keepLocalOptimistic(fetched, current, fetchedRoomId));
          if (data.project) {
            const p = data.project;
            setCurrentProject((cur) => (cur?.id === p.id ? { ...p, unread_count: cur.unread_count } : p));
          }
          if (data.artifacts) {
            setArtifacts(data.artifacts);
          } else {
            void refreshArtifacts(activeToken, projectId);
          }
          // 実行状態は pollRun と同じ順序ガードで適用する（後続ポーリングと競合しない）
          const guard = pollRunSeqRef.current;
          guard.applied = ++guard.issued;
          const run = data.current_run;
          guard.running = !!run && run.state === 'running';
          setCurrentRun(run ?? null);
          if (run && run.state === 'running' && data.execution_events) {
            const events = data.execution_events;
            setRunEvents((prev) => mergeRunEvents(prev, events, run.id));
            runCacheRef.current[projectId] = { run, events };
          } else if (!run) {
            setRunEvents([]);
            delete runCacheRef.current[projectId];
          }
        }
        messagesCacheRef.current[roomId] = fetched;
        deviceCache.write(`room-${roomId}`, fetched);
        // 既読は応答を待たずに送る
        apiRequest(`/chat/rooms/${roomId}/read`, { method: 'POST' }, activeToken).catch(() => null);
        setCurrentProject((current) =>
          current?.id === projectId ? { ...current, unread_count: 0 } : current,
        );
        markProjectReadLocally(projectId);
        void dismissNotificationsForProject(projectId);
        return data.project ?? known ?? null;
      } catch (error) {
        // セッション切れ(401)は onAuthFailure がログイン画面へ切替済み。
        // その上にエラーアラートを重ねない（以下の各catchも同様）。
        if (isAuthError(error)) return null;
        Alert.alert('Load failed', String((error as Error).message));
        return null;
      } finally {
        setLoadingMessages(false);
      }
    },
    [dismissNotificationsForProject, markProjectReadLocally, refreshArtifacts],
  );

  // ---- 押し込み同期（/chat/feed）----
  // アプリが前面にある間1本の SSE をつなぎ、全部屋の新着をメモリ/端末内の写しへ差し込む。
  // 復帰時は rooms-delta で「最後に受け取った時刻以降」を1往復で追いつく。
  // 追いついた後は写しが最新なので、部屋を開いても「最新の状態を取得中…」を出さない。
  const feedRef = useRef<{ lastAt: string | null; fresh: boolean; syncing: boolean }>({ lastAt: null, fresh: false, syncing: false });
  // この答えでダンのターンが終わった（新着の線の message の turn_end, 2026-10-14）: 答えを出すのと同時に、
  // この部屋の作業中の表示（吹き出しの「考え中」・停止ボタン・一覧の印）を止める。終わる前に出したポーリングが
  // 遅れて「実行中」と返っても点け直さない（止めた run と同じ扱い: settledByStopRef.runs）。
  const endTurn = useCallback(
    (roomId: string | undefined, end: { run_id?: string | null }) => {
      if (!roomId) return;
      if (end.run_id) settledByStopRef.current.runs.add(end.run_id);
      const project = projectsRef.current.find((p) => p.room_id === roomId);
      if (!project) return;
      pollRunSeqRef.current.running = false;
      setCurrentRun((cur) => (cur && cur.project_id === project.id && cur.state === 'running' ? { ...cur, state: 'completed' } : cur));
      dropStreamingProject(project.id);
      setProjects((cur) => cur.map((p) => (p.id === project.id && p.has_active_run ? { ...p, has_active_run: false } : p)));
    },
    [dropStreamingProject],
  );

  const applyFeedMessage = useCallback((msg: MessageResponse) => {
    const roomId = msg.room_id;
    if (!roomId || !msg.id) return;
    const cur = messagesCacheRef.current[roomId] ?? [];
    if (!cur.some((m) => m.id === msg.id)) {
      const merged = [msg, ...cur]
        .sort((a, b) => (b.created_at < a.created_at ? -1 : b.created_at > a.created_at ? 1 : 0))
        .slice(0, 100);
      messagesCacheRef.current[roomId] = merged;
      deviceCache.write(`room-${roomId}`, merged);
    }
    const currentRoom = projectsRef.current.find((p) => p.id === currentProjectIdRef.current)?.room_id;
    if (currentRoom === roomId) {
      setMessages((current) => (current.some((m) => m.id === msg.id) ? current : [msg, ...current]));
    }
    setProjects((current) => {
      let touched = false;
      const next = current.map((p) => {
        if (p.room_id !== roomId || (p.last_message_at || '') >= msg.created_at) return p;
        touched = true;
        return { ...p, last_message_at: msg.created_at, last_message_preview: (msg.content || '').slice(0, 80) };
      });
      return touched ? next : current;
    });
    if (msg.created_at > (feedRef.current.lastAt || '')) {
      feedRef.current.lastAt = msg.created_at;
      SecureStore.setItemAsync('done_feed_last_at', msg.created_at).catch(() => null);
    }
  }, []);
  const feedCatchUp = useCallback(async (activeToken: string, reason: string) => {
    const f = feedRef.current;
    if (f.syncing) return;
    if (!f.lastAt) {
      f.lastAt = (await SecureStore.getItemAsync('done_feed_last_at').catch(() => null)) || null;
    }
    if (!f.lastAt) return;
    f.syncing = true;
    const t0 = Date.now();
    try {
      const data = await apiRequest<{ messages: MessageResponse[]; server_time: string; complete: boolean }>(
        `/chat/rooms-delta?since=${encodeURIComponent(f.lastAt)}&limit=500`,
        {},
        activeToken,
      );
      for (const m of data.messages ?? []) applyFeedMessage(m);
      const mark = data.complete ? data.server_time : data.messages?.[data.messages.length - 1]?.created_at;
      if (mark) {
        f.lastAt = mark;
        SecureStore.setItemAsync('done_feed_last_at', mark).catch(() => null);
      }
      f.fresh = true;
      perfLog('feed-catchup', Date.now() - t0, { reason, received: data.messages?.length ?? 0 }, activeToken);
    } catch {
      /* 次の機会に */
    } finally {
      f.syncing = false;
    }
  }, [applyFeedMessage]);
  useEffect(() => {
    if (!token) return;
    const f = feedRef.current;
    // Exactly one line (one-line.ts). When it drops without an announcement: is the core down, or this phone's network?
    const line = oneLine(({ up, dropped }) => {
      const es = new EventSource<'hello' | 'message' | 'job' | 'run' | 'restarting'>(`${API_BASE_URL}/api/v1/chat/feed`, {
        headers: { Authorization: `Bearer ${token}` },
        pollingInterval: 0,
      });
      es.addEventListener('hello', (e) => {
        up();
        try {
          const d = JSON.parse((e as { data: string }).data) as { server_time: string };
          void feedCatchUp(token, 'connect').then(() => {
            if (!f.lastAt) {
              f.lastAt = d.server_time;
              SecureStore.setItemAsync('done_feed_last_at', d.server_time).catch(() => null);
            }
            f.fresh = true;
          });
        } catch {
          /* ignore */
        }
      });
      es.addEventListener('message', (e) => {
        try {
          const d = JSON.parse((e as { data: string }).data) as {
            room_id?: string;
            message: MessageResponse;
            turn_end?: { run_id?: string | null };
          };
          if (d?.message) applyFeedMessage(d.message);
          if (d?.turn_end) endTurn(d.room_id || d.message?.room_id, d.turn_end);
        } catch {
          /* ignore */
        }
      });
      // A job's state changed (server watches the job files): the call screen shows it at once, no polling.
      es.addEventListener('job', (e) => {
        try {
          DeviceEventEmitter.emit('dan-job', JSON.parse((e as { data: string }).data));
        } catch {
          /* ignore */
        }
      });
      // Dan's work in a room started or ended: the list's "working" mark follows at once instead of at its next reload.
      // A start lights it here; an end reloads the list (the server knows whether more work follows in that room).
      es.addEventListener('run', (e) => {
        try {
          const d = JSON.parse((e as { data: string }).data) as { project_id?: string; running?: boolean };
          if (d.running) setProjects((current) => current.map((p) => (p.id === d.project_id ? { ...p, has_active_run: true } : p)));
          else refreshProjects(token).catch(() => null);
        } catch {
          /* ignore */
        }
      });
      // The core is about to stop for a restart: cover the app until it answers again (restart-cover.tsx).
      es.addEventListener('restarting', (e) => {
        try {
          DeviceEventEmitter.emit(RESTARTING, { announced: true, started: JSON.parse((e as { data: string }).data).started });
        } catch {
          /* ignore */
        }
      });
      es.addEventListener('error', dropped);
      return es;
    }, () => {
      f.fresh = false;
      void coverIfDown(API_BASE_URL);
    });
    const sub = AppState.addEventListener('change', (state) => {
      if (state === 'active') {
        void feedCatchUp(token, 'resume');
        line.connectIfClosed();
      } else {
        // 背面では切る（バッテリー/接続数）。復帰時に delta で追いつく
        line.close();
        f.fresh = false;
      }
    });
    // Back from a restart: reconnect now instead of at the next retry (up to 30 s away); its hello catches up.
    const back = DeviceEventEmitter.addListener(BACK, () => {
      line.connect();
      refreshProjects(token).catch(() => null);
    });
    if (AppState.currentState === 'active') line.connect();
    return () => {
      line.stop();
      f.fresh = false;
      sub.remove();
      back.remove();
    };
  }, [token, applyFeedMessage, feedCatchUp, refreshProjects, endTurn]);

  const runSearch = useCallback(
    async (q: string) => {
      const roomId = currentProject?.room_id;
      const query = q.trim();
      if (!roomId || !query) {
        setSearchResults(null);
        return;
      }
      setSearchLoading(true);
      try {
        const data = await apiRequest<MessagesListResponse>(
          `/chat/rooms/${roomId}/messages/search?q=${encodeURIComponent(query)}&limit=50`,
          {},
          token,
        );
        setSearchResults(data.messages ?? []);
      } catch (error) {
        if (isAuthError(error)) return;
        Alert.alert(ui("Search failed","検索失敗"), String((error as Error).message));
        setSearchResults([]);
      } finally {
        setSearchLoading(false);
      }
    },
    [currentProject?.room_id, token],
  );

  // Jump from a search hit to that message in the transcript. If it's older than
  // the loaded 120-message window, pull a context window and merge it in first;
  // the pendingJump effect scrolls to it once it appears.
  const jumpToMessage = useCallback(
    async (msg: MessageResponse) => {
      setSearchOpen(false);
      setHighlightId(msg.id);
      const loaded = messages.some((m) => m.id === msg.id);
      if (loaded) {
        setPendingJumpId(msg.id);
        return;
      }
      const roomId = currentProject?.room_id;
      if (!roomId) return;
      try {
        const before = new Date(new Date(msg.created_at).getTime() + 2000).toISOString();
        const ctx = await apiRequest<MessagesListResponse>(
          `/chat/rooms/${roomId}/messages?limit=100&before=${encodeURIComponent(before)}`,
          {},
          token,
        );
        setMessages((prev) => {
          const map = new Map(prev.map((m) => [m.id, m]));
          for (const m of ctx.messages ?? []) map.set(m.id, m);
          return [...map.values()];
        });
        setPendingJumpId(msg.id);
      } catch {
        Alert.alert(ui("Could not open message","移動できません"), ui("Could not jump to this message.","メッセージへ移動できませんでした"));
      }
    },
    [messages, currentProject?.room_id, token],
  );

  // Complete a pending jump once the target message is in the list.
  useEffect(() => {
    if (!pendingJumpId) return;
    const target = chatListItems.find((item) => item.kind === 'message' && item.msg.id === pendingJumpId);
    if (!target) return;
    const t = setTimeout(() => {
      try {
        listRef.current?.scrollToItem({ item: target, animated: true, viewPosition: 0.5 });
      } catch {
        // ignore — onScrollToIndexFailed handles off-screen targets
      }
      setPendingJumpId(null);
    }, 180);
    return () => clearTimeout(t);
  }, [pendingJumpId, chatListItems]);

  // Clear the hit highlight a moment after a jump.
  useEffect(() => {
    if (!highlightId) return;
    const t = setTimeout(() => setHighlightId(null), 2200);
    return () => clearTimeout(t);
  }, [highlightId]);

  const loadInitialData = useCallback(
    async (activeToken: string, navigateHome = true) => {
      await refreshProjects(activeToken);
      // Cold-started from a notification tap: open that chat directly instead
      // of landing on (and resetting to) the projects list.
      const launchTarget = pendingLaunchProjectRef.current;
      if (launchTarget) {
        pendingLaunchProjectRef.current = null;
        setScreen('chat');
        setDrawerOpen(false);
        await loadProjectMessages(activeToken, launchTarget);
        return;
      }
      if (!navigateHome) {
        // Cold-start restore: do NOT force the projects list. If this launch was
        // a notification tap whose response wasn't ready yet when restoreSession
        // checked, the notification effect (getLastNotificationResponseAsync)
        // opens that chat a moment later — forcing 'projects' here would race it
        // and bounce the user straight back out of the chat that just opened.
        return;
      }
      setCurrentProject(null);
      setCurrentProjectId(null);
      setMessages([]);
      setArtifacts([]);
      setArtifactView(null);
      setScreen('projects');
    },
    [refreshProjects, loadProjectMessages],
  );

  const openProjectFromNotificationUrl = useCallback(
    async (url?: unknown) => {
      if (!token || typeof url !== 'string') return;
      await syncNotificationBadge(0);
      // アプリの新しい版の知らせ → ホーム（一番上に［更新する］が出ている）
      if (url.startsWith('/app-update')) {
        setScreen('projects');
        return;
      }
      // コラボ窓口の通知 → コラボチャット画面を直接開く
      const collabMatch = url.match(/\/collab\/([^/?#]+)/);
      if (collabMatch?.[1]) {
        setCollabRoom({ id: collabMatch[1] });
        setScreen('collabChat');
        return;
      }
      const match = url.match(/\/chat\/([^/?#]+)/);
      const projectId = match?.[1];
      if (!projectId) {
        await refreshProjects(token).catch(() => null);
        setScreen('projects');
        return;
      }
      setScreen('chat');
      setDrawerOpen(false);
      await loadProjectMessages(token, projectId);
      await refreshProjects(token).catch(() => null);
    },
    [loadProjectMessages, refreshProjects, syncNotificationBadge, token],
  );

  useEffect(() => {
    void syncNotificationBadge(unreadTotal);
  }, [syncNotificationBadge, unreadTotal]);

  // 現在地をダンに知らせる（アプリを開いている間だけ。チャットでも音声でも「この近く」に答えられるように）
  useEffect(() => {
    if (!token) return;
    let stop: (() => void) | null = null;
    const start = () => {
      void reportLocation(API_BASE_URL, token);
      void watchLocation(API_BASE_URL, token).then((s) => { stop = s; });
    };
    if (AppState.currentState === 'active') start();
    const sub = AppState.addEventListener('change', (state) => {
      if (state === 'active') start();
      else { stop?.(); stop = null; }
    });
    return () => { sub.remove(); stop?.(); };
  }, [token]);

  useEffect(() => {
    if (!token) return;
    const subscription = AppState.addEventListener('change', (state) => {
      if (state === 'active') {
        refreshProjects(token)
          .then((list) => {
            // 復帰ウォッチドッグ（Send固着の最終防衛）: 送信中フラグが立って
            // いるのに、サーバーはその部屋で何も実行していない＝ストリームが
            // バックグラウンド中に死んで固着した状態。ウォッチドッグや
            // タイムアウトはバックグラウンドではタイマーが進まず発火できない
            // ことがあるので、フォアグラウンド復帰時にサーバーの実状態
            // (has_active_run) と照合して強制解除する。送信直後の
            // 「まだ run が立ち上がっていない」瞬間を誤爆しないよう、
            // 送信から15秒は様子を見る。
            if (
              inFlightSendsRef.current.size > 0 &&
              Date.now() - lastSendAtRef.current > 15_000
            ) {
              // 部屋別に照合し、固着した部屋だけを解除する（他室の生きた
              // ストリームは無傷で続行させる）。
              for (const pid of Array.from(inFlightSendsRef.current.keys())) {
                const target = list.find((p) => p.id === pid);
                if (target?.has_active_run) continue;
                // 生き残りフローに後始末を放棄させる（この部屋の世代だけ進める）
                cancelGenRef.current.set(pid, (cancelGenRef.current.get(pid) ?? 0) + 1);
                for (const [key, stream] of Array.from(activeStreamsRef.current.entries())) {
                  if (stream.projectId !== pid) continue;
                  activeStreamsRef.current.delete(key);
                  stream.close();
                }
                dropStreamingProject(pid);
                setUploadProgress(null);
              }
            }
          })
          .catch(() => null);
        // Reload the open chat too: a reply that finished while the app was
        // backgrounded never streams in (the SSE connection is suspended).
        // Only do this when the user is *actually viewing* that chat — doing
        // it whenever a currentProjectId exists would silently mark the
        // last-opened room as read just by foregrounding the app (the chat
        // list would never keep an unread badge long enough to see).
        if (screenRef.current === 'chat' && currentProjectIdRef.current) {
          loadProjectMessages(token, currentProjectIdRef.current).catch(() => null);
        }
      }
    });
    return () => subscription.remove();
  }, [refreshProjects, loadProjectMessages, dropStreamingProject, token]);

  // Keep the unread badge honest even when the room is read on another device
  // (e.g. the PC). Without this poll the local projects cache — and therefore
  // the header badge and OS app-icon badge — could stay > 0 until the next
  // foreground/notification refresh. 20s is frequent enough to feel live but
  // light on the backend.
  useEffect(() => {
    if (!token) return;
    const id = setInterval(() => {
      if (AppState.currentState === 'active') {
        refreshProjects(token).catch(() => null);
      }
    }, 20000);
    return () => clearInterval(id);
  }, [refreshProjects, token]);

  // Poll the OPEN chat for new messages while the user is sitting in it. Without
  // this, a message that arrives after the immediate stream — Dan's scheduled
  // auto follow-up, or a reply from another device — would not show until the
  // user backgrounds/foregrounds, taps a push, or pulls to refresh. Mirrors the
  // PC web chat, which polls its messages every few seconds while idle. Off
  // while backgrounded, and off for the chat that is actively streaming (its
  // SSE stream drives updates — but a DIFFERENT chat viewed during a background
  // stream still polls, so its messages stay fresh).
  useEffect(() => {
    if (!token || screen !== 'chat') return;
    const roomId = currentProject?.room_id;
    if (!roomId) return;
    if (streamingHere) return;
    const projectId = currentProject?.id;
    const id = setInterval(() => {
      if (AppState.currentState !== 'active') return;
      apiRequest<MessagesListResponse>(`/chat/rooms/${roomId}/messages?limit=${CHAT_INITIAL_FETCH_LIMIT}`, {}, token)
        .then((data) => {
          if (!data?.messages) return;
          setMessages((current) => keepLocalOptimistic(data.messages, current, roomId));
          // The chat is open ⇒ a reply that just arrived is already read. Mark it
          // read on the server (only when the newest message actually changed) so
          // leaving the chat doesn't leave a phantom unread badge behind.
          const last = data.messages[data.messages.length - 1];
          if (last && last.id !== lastSyncedMsgIdRef.current) {
            lastSyncedMsgIdRef.current = last.id;
            apiRequest(`/chat/rooms/${roomId}/read`, { method: 'POST' }, token).catch(() => null);
            if (projectId) markProjectReadLocally(projectId);
          }
        })
        .catch(() => null);
    }, 4000);
    return () => clearInterval(id);
  }, [token, screen, streamingHere, currentProject?.room_id, currentProject?.id, markProjectReadLocally]);

  // Poll the live run for the OPEN chat so the in-progress timeline shows even
  // when the SSE stream isn't this device's (e.g. we navigated back into a chat
  // Dan is still working on, or another device sent the message). Mirrors the
  // web chat's 2s current-run / execution-events polling. The SSE handler also
  // calls pollRun directly for low latency while actively streaming here.
  useEffect(() => {
    if (!token || screen !== 'chat') return;
    // currentProject（詳細）ではなく currentProjectId（開いた瞬間に確定）で
    // 起動する。通知起動などで一覧に無い部屋を開いた場合、従来は詳細取得の
    // 1往復が終わるまでポーリングが始まらなかった。
    const projectId = currentProjectId;
    if (!projectId) return;
    let cancelled = false;
    const tick = () => {
      if (AppState.currentState === 'active' && !cancelled) {
        void pollRun(token, projectId);
      }
    };
    tick();
    const id = setInterval(tick, 2500);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [token, screen, currentProjectId, pollRun]);

  // 画面＝実体: チャット画面に入るたび（部屋の切替だけでなく、一覧から同じ
  // 部屋を開き直した時も）ライブ実行表示を「その時点で分かっている実態」に
  // 合わせる。
  // - 一覧が「作業中」(has_active_run) を知っている部屋: 前回ポーリングの
  //   キャッシュ（本物の run + 作業ログ）があればそれを即描画、無ければ
  //   プレースホルダ run で停止ボタン＋スピナーだけ即点灯する。従来は無条件で
  //   null にリセット→2往復のポーリングが届くまで数秒間「ダンが止まっている」
  //   ように見えた（既に手元にある情報を捨てていた）。詳細は直後のポーリング
  //   （画面遷移で即発火）が差し替える。
  // - それ以外の部屋: 従来どおり即リセットし、古い「実行中」を残さない
  //   （da4932b の残像対策はこちら側で維持）。
  useEffect(() => {
    if (screen !== 'chat') return;
    const pid = currentProject?.id;
    // currentProjectIdRef との照合: 通知起動などで「開いた部屋のID」だけ
    // 先に確定し currentProject がまだ前の部屋を指している間は、前の部屋の
    // 実行状態を新しい部屋に点灯させない（ref はこの効果より先に宣言された
    // 効果で同一コミット内に更新済み）。
    if (pid && pid === currentProjectIdRef.current && currentProject?.has_active_run) {
      const cached = runCacheRef.current[pid];
      if (cached && cached.run.state === 'running') {
        setCurrentRun(cached.run);
        setRunEvents(cached.events);
      } else {
        setCurrentRun({
          id: `placeholder-${pid}`,
          project_id: pid,
          state: 'running',
          created_at: new Date().toISOString(),
        });
        setRunEvents([]);
      }
    } else {
      setCurrentRun(null);
      setRunEvents([]);
    }
    // has_active_run は「開いた瞬間の一覧の知識」を読みたいだけなので依存に
    // 入れない（部屋を見ている最中の一覧更新でこの効果を再発火させない —
    // 見ている間の実態は pollRun が所有する）。
  }, [screen, currentProject?.id]);

  // 同期カーソルは部屋の切替時のみリセット。
  useEffect(() => {
    lastSyncedMsgIdRef.current = null;
  }, [currentProject?.id]);

  useEffect(() => {
    if (!token) return;

    const received = Notifications.addNotificationReceivedListener((event) => {
      refreshProjects(token).catch(() => null);
      // If the push is for the room the user is currently viewing, reload its
      // messages so the new reply appears without a manual refresh. The ref
      // gives us the latest project id without making this effect re-subscribe
      // on every project switch.
      const url = event.request.content.data?.url;
      if (typeof url === 'string') {
        const match = url.match(/\/chat\/([^/?#]+)/);
        const pid = match?.[1];
        if (pid && pid === currentProjectIdRef.current) {
          loadProjectMessages(token, pid).catch(() => null);
        }
      }
    });
    // Dan called the owner (server: owner_summon). Tapping it answers (the ringing stops); tapping a ringing one also
    // starts a call in that room at once, and the call's Dan says why he called.
    const answerSummon = (data: Record<string, unknown> | undefined) => {
      const id = typeof data?.summon_id === 'string' ? data.summon_id : '';
      if (!id || answeredSummonsRef.current.has(id)) return;
      answeredSummonsRef.current.add(id);
      void fetch(`${API_BASE_URL}/api/v1/summon/${id}/answer`, {method:'POST', headers:{Authorization:`Bearer ${token}`}}).catch(() => null);
      if (data?.call && typeof data.room_id === 'string') voiceRef.current.start({roomId:data.room_id,chatTitle:'Dan',apiBase:API_BASE_URL,token});
    };
    const response = Notifications.addNotificationResponseReceivedListener((event) => {
      answerSummon(event.notification.request.content.data as Record<string, unknown> | undefined);
      void openProjectFromNotificationUrl(event.notification.request.content.data?.url);
    });

    Notifications.getLastNotificationResponseAsync()
      .then((event) => {
        if (event) {
          answerSummon(event.notification.request.content.data as Record<string, unknown> | undefined);
          void openProjectFromNotificationUrl(event.notification.request.content.data?.url);
        }
      })
      .catch(() => null);

    return () => {
      received.remove();
      response.remove();
    };
  }, [loadProjectMessages, openProjectFromNotificationUrl, refreshProjects, token]);

  // Restore the notification toggle state on launch. `notificationStatus` is
  // plain component state, so without this it always resets to 'Off'. The
  // source of truth is "we saved a subscription" AND "the OS still grants
  // permission" (the user may have revoked it from system settings).
  useEffect(() => {
    if (!token) return;
    let alive = true;
    (async () => {
      try {
        const enabled = await SecureStore.getItemAsync(PUSH_KEY);
        if (enabled !== '1') return;
        const perm = await Notifications.getPermissionsAsync();
        if (!alive) return;
        if (perm.status === 'granted') {
          setNotificationStatus('On');
        } else {
          setNotificationStatus('Off');
          await SecureStore.setItemAsync(PUSH_KEY, '0').catch(() => null);
        }
      } catch {
        // best-effort: leave the default 'Off'
      }
    })();
    return () => {
      alive = false;
    };
  }, [token]);

  useEffect(() => {
    let alive = true;
    async function restoreSession() {
      console.info('DanStart restore begin');
      const storedToken = await SecureStore.getItemAsync(TOKEN_KEY);
      console.info('DanStart token', !!storedToken);
      if (!storedToken) {
        if (alive) setAuth({ status: 'signed_out' });
        return;
      }

      // If this launch was triggered by tapping a push, remember which chat to
      // open. loadInitialData (below) reads this and jumps to that chat instead
      // of resetting to the projects list. Captured up-front so it can't lose a
      // race with the projects reset.
      try {
        const launch = await Notifications.getLastNotificationResponseAsync();
        const launchUrl = launch?.notification?.request?.content?.data?.url;
        const launchMatch =
          typeof launchUrl === 'string' ? launchUrl.match(/\/chat\/([^/?#]+)/) : null;
        if (launchMatch?.[1]) pendingLaunchProjectRef.current = launchMatch[1];
      } catch {
        // best-effort — fall back to the projects list
      }

      console.info('DanStart notification checked');
      // Cold-starting from a notification tap, the network is often not ready
      // for a moment. Only a real 401 means the token is invalid — for any
      // transient failure we retry and, crucially, never discard the saved
      // token (discarding it was what logged the user out).
      for (let attempt = 0; attempt < 4 && alive; attempt++) {
        try {
          console.info('DanStart me request', attempt);
          const restoredUser = await apiRequest<UserResponse>('/chat/me', {}, storedToken);
          console.info('DanStart me ok', alive);
          if (!alive) return;
          // apiRequest 内部の自動リフレッシュでトークンが更新されている場合が
          // あるので、保存済みの最新トークンで状態を作る（期限切れ間近の
          // storedToken を状態に固定しない）。
          const activeToken = (await SecureStore.getItemAsync(TOKEN_KEY)) ?? storedToken;
          setAuth({ status: 'signed_in', token: activeToken, user: restoredUser });
          // navigateHome=false: don't force the projects list on cold start, so a
          // notification-tap launch isn't bounced out of its chat (see loadInitialData).
          await loadInitialData(activeToken, false);
          console.info('DanStart initial data loaded');
          return;
        } catch (error) {
          if ((error as { status?: number }).status === 401) {
            await SecureStore.deleteItemAsync(TOKEN_KEY);
            await SecureStore.deleteItemAsync(REFRESH_TOKEN_KEY);
            await SecureStore.deleteItemAsync(PROJECT_KEY);
            if (alive) setAuth({ status: 'signed_out' });
            return;
          }
          await new Promise((resolve) => setTimeout(resolve, 1500));
        }
      }
      // Retries exhausted but not a 401: keep the token so the next launch
      // restores the session; just fall back to the signed-out screen.
      if (alive) setAuth({ status: 'signed_out' });
    }
    restoreSession();
    return () => {
      alive = false;
    };
  }, [loadInitialData]);

  // Chrome やほかのアプリでエディターの住所（https://dan.paina.info/production-workspace?room_id=…）を開くと、
  // このアプリに渡ってくる（app.json の intentFilters と /.well-known/assetlinks.json）。ログインが済んでから中の画面で開く。
  const [linkedEditor, setLinkedEditor] = useState<string | null>(null);
  useEffect(() => {
    const take = (url: string | null) => { if (url && isEditorUrl(url)) setLinkedEditor(url); };
    void Linking.getInitialURL().then(take).catch(() => {});
    const sub = Linking.addEventListener('url', (ev) => take(ev.url));
    return () => sub.remove();
  }, []);
  useEffect(() => {
    if (!linkedEditor || auth.status !== 'signed_in') return;
    setLinkedEditor(null);
    void openEditor(linkedEditor);
  }, [linkedEditor, auth.status]);

  // 制作エディターを開いている間だけ、スマホを横にすると横の画面になる（2026-11-17 本人「横画面のときも同じように
  // 動かしたい」）。ほかの画面は今までどおり縦に固定。
  const editorOpen = screen === 'artifact' && !!artifactView?.editor;
  useEffect(() => {
    if (Platform.OS !== 'android' && Platform.OS !== 'ios') return;
    if (editorOpen) void ScreenOrientation.unlockAsync().catch(() => {});
    else void ScreenOrientation.lockAsync(ScreenOrientation.OrientationLock.PORTRAIT_UP).catch(() => {});
  }, [editorOpen]);
  // エディターを開いている間は、Android の下のボタンの帯も隠す（上の時計の帯は StatusBar の hidden、題の帯は出さない）。
  // 映像・タイムライン・チャットだけで画面を全部使う（2026-11-18 本人「何も意識しなくても無い状態にしたい」）。
  // 帯は画面の端からなぞると一時的に出て、少しで自然に消える。
  useEffect(() => {
    if (Platform.OS !== 'android' || !editorOpen) return;
    void NavigationBar.setVisibilityAsync('hidden').catch(() => {});
    return () => { void NavigationBar.setVisibilityAsync('visible').catch(() => {}); };
  }, [editorOpen]);
  const screenSize = useWindowDimensions();
  const landscape = screenSize.width > screenSize.height;

  useEffect(() => {
    const subscription = BackHandler.addEventListener('hardwareBackPress', () => {
      if (screen === 'artifact') {
        setScreen(artifactView?.homeVoice ? 'projects' : artifactView?.fromCollab ? 'collabChat' : currentProject ? 'chat' : 'projects');
        return true;
      }
      if (screen === 'collabChat') {
        setScreen('collab');
        return true;
      }
      if (screen === 'collab') {
        setScreen('projects');
        return true;
      }
      if (screen === 'pinebudsReading') { setScreen('settings'); return true; }
      if (screen === 'settings') { setScreen('projects'); return true; }
      if (screen !== 'chat') return false;
      setScreen('projects');
      setDrawerOpen(false);
      return true;
    });
    return () => subscription.remove();
  }, [currentProject, screen, artifactView?.fromCollab, artifactView?.homeVoice]);

  async function handleLogin() {
    const cleanEmail = email.trim();
    if (!cleanEmail || !password) {
      Alert.alert(ui("Missing input","入力が必要です"), ui("Email and password are required.","メールアドレスとパスワードを入力してください。"));
      return;
    }

    setLoginBusy(true);
    try {
      const result = await apiRequest<{ access_token: string; refresh_token?: string }>('/chat/login', {
        method: 'POST',
        body: JSON.stringify({ email: cleanEmail, password }),
      });
      await SecureStore.setItemAsync(TOKEN_KEY, result.access_token);
      if (result.refresh_token) {
        await SecureStore.setItemAsync(REFRESH_TOKEN_KEY, result.refresh_token);
      }
      const signedInUser = await apiRequest<UserResponse>('/chat/me', {}, result.access_token);
      setAuth({ status: 'signed_in', token: result.access_token, user: signedInUser });
      setPassword('');
      await loadInitialData(result.access_token);
    } catch (error) {
      Alert.alert(ui("Login failed","ログインできませんでした"), String((error as Error).message));
    } finally {
      setLoginBusy(false);
    }
  }

  async function handleLogout() {
    if (token && Platform.OS === 'android' && DanSmsForwarder) {
      await apiRequest('/otp/apk/register', { method: 'DELETE' }, token).catch(() => null);
      await DanSmsForwarder.disable().catch(() => null);
    }
    await SecureStore.deleteItemAsync(TOKEN_KEY);
    await SecureStore.deleteItemAsync(REFRESH_TOKEN_KEY);
    await SecureStore.deleteItemAsync(PROJECT_KEY);
    setMessages([]);
    setProjects([]);
    setCurrentProject(null);
    setCurrentProjectId(null);
    setArtifacts([]);
    setArtifactView(null);
    setAuth({ status: 'signed_out' });
  }

  async function handleSelectProject(projectId: string) {
    // No streaming guard: streams are per-project (streamingProjects), so
    // navigating between chats never blocks or disturbs a live stream.
    if (!token) return;
    const project = projects.find((item) => item.id === projectId) ?? null;
    setDrawerOpen(false);
    setMessages([]);
    setCurrentProject(project);
    setCurrentProjectId(projectId);
    setArtifacts([]);
    setArtifactView(null);
    setScreen('chat');
    void loadProjectMessages(token, projectId);
  }

  async function handleNewProject() {
    if (!token) return;
    try {
      const project = await apiRequest<ProjectResponse>(
        '/projects',
        {
          method: 'POST',
          body: JSON.stringify({ title: '新しいプロジェクト' }),
        },
        token,
      );
      setProjects((current) => [project, ...current.filter((item) => item.id !== project.id)]);
      setCurrentProject(project);
      setCurrentProjectId(project.id);
      await SecureStore.setItemAsync(PROJECT_KEY, project.id);
      setMessages([]);
      setScreen('chat');
      setDrawerOpen(false);
    } catch (error) {
      if (isAuthError(error)) return;
      Alert.alert('Could not create project', String((error as Error).message));
    }
  }

  async function handleTogglePin(project: ProjectResponse) {
    if (!token) return;
    try {
      await apiRequest(
        `/projects/${project.id}`,
        { method: 'PATCH', body: JSON.stringify({ pinned: !project.pinned_at }) },
        token,
      );
      await refreshProjects(token).catch(() => null);
    } catch (error) {
      if (isAuthError(error)) return;
      Alert.alert('Pin failed', String((error as Error).message));
    }
  }

  async function handleDeleteProject(project: ProjectResponse) {
    if (!token) return;
    try {
      await apiRequest(`/projects/${project.id}`, { method: 'DELETE' }, token);
      if (project.id === currentProjectId) {
        setCurrentProject(null);
        setCurrentProjectId(null);
        setMessages([]);
        setArtifacts([]);
        await SecureStore.deleteItemAsync(PROJECT_KEY).catch(() => null);
        setScreen('projects');
      }
      await refreshProjects(token).catch(() => null);
    } catch (error) {
      if (isAuthError(error)) return;
      Alert.alert(ui("Delete failed","削除できませんでした"), String((error as Error).message));
    }
  }

  function handleProjectLongPress(project: ProjectResponse) {
    setActionSheet({ project, mode: 'menu' });
  }

  async function handleToggleSmsForwarding() {
    if (!token) return;
    if (Platform.OS !== 'android' || !DanSmsForwarder) {
      Alert.alert('Android APK required', 'SMS OTP forwarding is available in the installed Android APK.');
      return;
    }

    const previous = smsForwardingStatus;
    setSmsForwardingStatus('Updating...');
    try {
      if (previous === 'On') {
        await apiRequest('/otp/apk/register', { method: 'DELETE' }, token);
        await DanSmsForwarder.disable();
        setSmsForwardingStatus('Off');
        return;
      }

      const permission = await PermissionsAndroid.request(
        PermissionsAndroid.PERMISSIONS.RECEIVE_SMS,
        {
          title: ui("SMS OTP forwarding","SMS認証コードの転送"),
          message: 'Done uses received SMS messages only to forward one-time authentication codes to your browser session.',
          buttonPositive: 'Allow',
          buttonNegative: 'Cancel',
        },
      );
      if (permission !== PermissionsAndroid.RESULTS.GRANTED) {
        setSmsForwardingStatus('Permission denied');
        return;
      }

      const registration = await apiRequest<{ device_token: string }>(
        '/otp/apk/register',
        {
          method: 'POST',
          body: JSON.stringify({ device_name: Device.modelName || 'Android device' }),
        },
        token,
      );
      await DanSmsForwarder.configure(API_BASE_URL, registration.device_token);
      setSmsForwardingStatus('On');
    } catch (error) {
      setSmsForwardingStatus(previous);
      Alert.alert('SMS forwarding setup failed', String((error as Error).message));
    }
  }

  async function handleToggleAllSms() {
    if (Platform.OS !== 'android' || !DanSmsForwarder?.setAllSms) return;
    if (smsForwardingStatus !== 'On') {
      Alert.alert('SMSの転送がオフです', '先に「SMS認証コードの転送」をオンにしてください。');
      return;
    }
    const next = !allSms;
    setAllSms(next);
    try {
      await DanSmsForwarder.setAllSms(next);
    } catch {
      setAllSms(!next);
    }
  }

  // 設定「スマホで記録」: until the pin is worn, this phone's microphone feeds the always-on recording (DanPhoneLifelog).
  async function handleTogglePhoneRecord() {
    if (Platform.OS !== 'android' || !NativeModules.DanVoiceCall?.phoneRecording) return;
    const next = !phoneRecord;
    if (next) {
      const mic = await PermissionsAndroid.request(PermissionsAndroid.PERMISSIONS.RECORD_AUDIO);
      if (mic !== PermissionsAndroid.RESULTS.GRANTED) {
        Alert.alert(ui('Microphone permission required','マイクの許可が必要です'), ui('Allow the microphone for Done in your device settings.','設定アプリで Done にマイクの使用を許可してください。'));
        return;
      }
      if (Number(Platform.Version) >= 33) await PermissionsAndroid.request(PermissionsAndroid.PERMISSIONS.POST_NOTIFICATIONS).catch(() => undefined);
    }
    setPhoneRecord(next);
    try {
      await NativeModules.DanVoiceCall.phoneRecording(next, API_BASE_URL);
    } catch {
      setPhoneRecord(!next);
    }
  }

  async function handleToggleNotifications() {
    if (!token) return;
    if (!Device.isDevice) {
      setNotificationStatus('Physical device required');
      return;
    }

    // Currently On -> turn Off by removing the server-side push subscription.
    // (OS-level permission cannot be revoked from inside the app; "Off" here
    // means Dan will no longer push to this device.)
    if (notificationStatus === 'On') {
      const previous = notificationStatus;
      setNotificationStatus('Updating...');
      try {
        const expoToken = await Notifications.getExpoPushTokenAsync({
          projectId: EAS_PROJECT_ID,
        });
        await apiRequest(
          '/push/native/unsubscribe',
          {
            method: 'POST',
            body: JSON.stringify({ token: expoToken.data }),
          },
          token,
        );
        await SecureStore.setItemAsync(PUSH_KEY, '0').catch(() => null);
        setNotificationStatus('Off');
      } catch (error) {
        setNotificationStatus(previous);
        Alert.alert('Could not turn off notifications', String((error as Error).message));
      }
      return;
    }

    // Off -> turn On.
    setNotificationStatus('Updating...');
    try {
      if (Platform.OS === 'android') {
        await Notifications.setNotificationChannelAsync('default', {
          name: 'Done',
          importance: Notifications.AndroidImportance.MAX,
          vibrationPattern: [0, 250, 250, 250],
          lightColor: '#162e27',
        });
      }

      const current = await Notifications.getPermissionsAsync();
      let finalStatus = current.status;
      if (finalStatus !== 'granted') {
        const requested = await Notifications.requestPermissionsAsync();
        finalStatus = requested.status;
      }
      if (finalStatus !== 'granted') {
        setNotificationStatus('Permission denied');
        return;
      }

      const expoToken = await Notifications.getExpoPushTokenAsync({
        projectId: EAS_PROJECT_ID,
      });
      await apiRequest(
        '/push/native/subscribe',
        {
          method: 'POST',
          body: JSON.stringify({ token: expoToken.data }),
        },
        token,
      );
      await SecureStore.setItemAsync(PUSH_KEY, '1').catch(() => null);
      setNotificationStatus('On');
    } catch (error) {
      setNotificationStatus('Failed');
      Alert.alert('Notification setup failed', String((error as Error).message));
    }
  }

  async function pickMedia() {
    setAttachSheetOpen(false);
    try {
      const perm = await ImagePicker.requestMediaLibraryPermissionsAsync();
      if (!perm.granted) {
        Alert.alert(ui("Permission required","権限が必要です"), ui("Allow photo access in your device settings.","設定アプリから写真へのアクセスを許可してください。"));
        return;
      }
      const result = await ImagePicker.launchImageLibraryAsync({
        mediaTypes: ['images', 'videos'],
        allowsMultipleSelection: true,
        quality: 0.9,
      });
      if (result.canceled) return;
      const picked: PendingAttachment[] = result.assets.map((a, i) => {
        const isVideo = a.type === 'video';
        const name =
          a.fileName || `${isVideo ? 'video' : 'image'}-${Date.now()}-${i}.${isVideo ? 'mp4' : 'jpg'}`;
        return {
          key: `${a.assetId || a.uri}-${i}-${Date.now()}`,
          uri: a.uri,
          name,
          mime: a.mimeType || (isVideo ? 'video/mp4' : 'image/jpeg'),
          kind: isVideo ? 'video' : 'image',
          size: typeof a.fileSize === 'number' ? a.fileSize : undefined,
        };
      });
      setAttachments((cur) => [...cur, ...picked]);
    } catch (error) {
      Alert.alert(ui("Selection failed","選択に失敗しました"), String((error as Error).message));
    }
  }

  async function pickDocument() {
    setAttachSheetOpen(false);
    try {
      const result = await DocumentPicker.getDocumentAsync({
        multiple: true,
        copyToCacheDirectory: true,
      });
      if (result.canceled) return;
      const picked: PendingAttachment[] = result.assets.map((a, i) => {
        const name = a.name || `file-${Date.now()}-${i}`;
        const kind: PendingAttachment['kind'] = /\.(mp4|mov|m4v|webm|avi|mkv)$/i.test(name)
          ? 'video'
          : /\.(png|jpe?g|gif|webp|heic|heif)$/i.test(name)
            ? 'image'
            : 'file';
        return {
          key: `${a.uri}-${i}-${Date.now()}`,
          uri: a.uri,
          name,
          mime: a.mimeType || 'application/octet-stream',
          kind,
          size: typeof a.size === 'number' ? a.size : undefined,
        };
      });
      setAttachments((cur) => [...cur, ...picked]);
    } catch (error) {
      Alert.alert(ui("Selection failed","選択に失敗しました"), String((error as Error).message));
    }
  }

  function removeAttachment(key: string) {
    setAttachments((cur) => cur.filter((a) => a.key !== key));
  }

  // チャットのタイトル自動生成（Web版と同条件）。ターン完了後、タイトルが既定
  // （新しいプロジェクト）のままなら suggest-title で生成して保存する。
  // 多重発火は guard で防ぎ、既にカスタム名なら何もしない。
  const titleGenGuard = useRef<Set<string>>(new Set());
  const maybeGenerateTitle = useCallback(
    async (projectId: string, roomId: string) => {
      if (!token || titleGenGuard.current.has(projectId)) return;
      const proj =
        projects.find((p) => p.id === projectId) ||
        (currentProjectIdRef.current === projectId ? currentProject ?? undefined : undefined);
      const title = (proj?.title || '').trim();
      if (title && title !== '新しいプロジェクト') return;
      titleGenGuard.current.add(projectId);
      try {
        const res = await apiRequest<{ title: string }>(
          `/projects/suggest-title?room_id=${roomId}`,
          {},
          token,
        );
        const suggested = (res?.title || '').trim();
        if (suggested && suggested !== '新しいプロジェクト') {
          await apiRequest<ProjectResponse>(
            `/projects/${projectId}`,
            { method: 'PATCH', body: JSON.stringify({ title: suggested }) },
            token,
          );
          await refreshProjects(token).catch(() => null);
        }
      } catch {
        // best-effort（失敗時は次のターンで再試行）
      } finally {
        titleGenGuard.current.delete(projectId);
      }
    },
    [token, projects, currentProject, refreshProjects],
  );

  handleSendRef.current = handleSend;
  // 部品（選択ボタン・入力欄）の答えの送信: PC の project-chat-panel.tsx と同じ決め方（2026-10-23。それまでは送れなかった
  // 時も「送っています…」のまま固まった）。保存の echo（user_message）が来たら保存済み。来ないまま終わった時（連打の
  // 間引き・送る前の失敗・切断も含む）は、この送信 ID の保存をサーバーに聞いて決める（保存済み／保存されていない／
  // 分からない）。ダンの処理が始まった印（返事・追い連絡）を見たかは onEnded で知らせる。同じ ID の送り直しは二重に保存されない。
  async function handleSend(text?: string, answer?: ShapeAnswerSend) {
    if (!answer) return handleSendInner(text);
    const roomId = currentProject?.room_id;
    if (answer.background && currentProject && (inFlightSendsRef.current.get(currentProject.id) ?? 0) > 0) {
      answer.onFailed(SEND_BUSY);
      return;
    }
    const track: AnswerTrack = { saved: null, startSeen: false };
    try {
      await handleSendInner(text, answer, track);
    } catch {
      // 決めるのは下の照会
    }
    if (!track.saved) {   // 保存の echo を見ていれば、その場で onSaved を知らせてある
      let verdict: 'saved' | 'not saved' | 'unknown' = 'unknown';
      try {
        const r = roomId && token
          ? await apiRequest<{ saved: boolean; message?: MessageResponse; started?: boolean | null; start?: string | null }>(
            `/chat/rooms/${roomId}/messages/${encodeURIComponent(answer.id)}/saved`, {}, token)
          : null;
        if (r && r.saved === true && r.message) {
          const row = r.message;
          setMessages((current) => upsertMessage(current, row));
          answer.onSaved(row, { started: r.started, start: r.start });
          verdict = 'saved';
        } else if (r && r.saved === false) verdict = 'not saved';
      } catch {
        verdict = 'unknown';
      }
      if (verdict !== 'saved') answer.onFailed(verdict);
    }
    answer.onEnded?.(track.startSeen);
  }

  // text: 入力欄の代わりに送る文（確認カードの答えなど）。入力欄の下書き・添付には触らない。
  // answer: 部品の答えの時の照合情報と送信 ID（上の handleSend）。track に保存の echo とダンの処理の開始の印を書く
  async function handleSendInner(text?: string, answer?: ShapeAnswerSend, track?: AnswerTrack) {
    if (!token) return;
    const answerTo = answer?.answerTo;
    // 連打ガード（以前は sending が兼ねていたが、追い連絡を許可するため時刻で弾く）。部品の答えは部品が二重押しを止める
    const tappedAt = Date.now();
    if (!answer && tappedAt - lastSendAtRef.current < 700) return;
    lastSendAtRef.current = tappedAt;
    // このフローが属する部屋と、開始時点のその部屋のキャンセル世代。
    // 以降で世代がずれていたらこの部屋の停止ボタン（または復帰ウォッチ
    // ドッグ）がリセット済みなので、このフローは送信状態に触らず静かに退場。
    // slotPid は created_project_id イベント（サーバー側で部屋が差し替わる
    // 稀な経路）で移行されるため let。
    let slotPid: string | null = null;
    let cancelGenAtSend = 0;
    // 送信状態の解除は部屋別カウンタ方式: 各フローが開始時にその部屋の枠を
    // 1本確保し、決着時に1本返す。その部屋の最後の1本が返った時だけその
    // 部屋のストリーミング状態を畳む。released ガードで二重返却を防ぐ。
    let sendSlotReleased = false;
    const releaseSendSlot = () => {
      if (sendSlotReleased || !slotPid) return;
      sendSlotReleased = true;
      const pid = slotPid;
      if (genOf(pid) !== cancelGenAtSend) return; // この部屋のキャンセル側がリセット済み
      const left = Math.max(0, (inFlightSendsRef.current.get(pid) ?? 0) - 1);
      if (left === 0) {
        dropStreamingProject(pid);
      } else {
        inFlightSendsRef.current.set(pid, left);
      }
    };
    const content = (text ?? draft).trim();
    const pending = text === undefined ? attachments : [];
    if (!content && pending.length === 0) return;

    // 送信前にサイズ超過を弾く。ここで return すれば入力欄・添付はそのまま残る
    // ので「押した瞬間に全部消えて理由も分からない」状態にならない。
    const tooBig = pending.filter((a) => typeof a.size === 'number' && a.size > MAX_UPLOAD_BYTES);
    if (tooBig.length > 0) {
      setAttachmentError(ui('This file is too large. You can send files up to 2 GB.','このファイルは大きすぎます。2GBまで送信できます。'));
      return;
    }

    let project = currentProject;
    if (!project) {
      try {
        project = await apiRequest<ProjectResponse>(
          '/projects',
          {
            method: 'POST',
            body: JSON.stringify({ title: '新しいプロジェクト' }),
          },
          token,
        );
      } catch (error) {
        // ここは送信フラグ確保前なので固着はしないが、失敗を握りつぶすと
        // 「押しても無反応」になる（unhandled rejection）。
        if (!isAuthError(error)) {
          Alert.alert(ui("Send failed","送信できませんでした"), String((error as Error).message));
        }
        return;
      }
      setCurrentProject(project);
      setCurrentProjectId(project.id);
      await SecureStore.setItemAsync(PROJECT_KEY, project.id);
      setScreen('chat');
      setProjects((current) => [project!, ...current.filter((item) => item.id !== project!.id)]);
    }

    if (!project.room_id) {
      Alert.alert(ui("Send failed","送信できませんでした"), 'This project does not have a room yet.');
      return;
    }

    setAttachmentError(null);
    const sentTimelineRefs = timelineRefs;
    if (text === undefined) {
      setDraft('');
      setAttachments([]);
    }
    setTimelineRefs([]);
    // この部屋の送信フローを1本確保（追い連絡でも1本として数える）。
    slotPid = project.id;
    cancelGenAtSend = genOf(project.id);
    acquireSendSlot(project.id);

    // LINE風: 送信した瞬間に動画/画像入りのメッセージを画面に出し、アップロードは
    // その動画の上の円形リングが満ちていく形で進める。完了したらローカルURIを
    // サーバーURLへ差し替えて Dan に送信する。失敗時は楽観メッセージを取り消す。
    // 送信の瞬間に発行する本物のメッセージID（サーバーはこれを行IDにする）。画面の仮の行も同じ id にするので、
    // エコーでも部屋のフィードでも同じ行が置き換わるだけ（二重に出ない）。
    const clientMessageId = answer?.id ?? uuidv4();
    const optimisticId = clientMessageId;
    const sentAt = Date.now();
    for (const [id, entry] of sentInputsRef.current) if (sentAt - entry.at > 3_600_000) sentInputsRef.current.delete(id);
    sentInputsRef.current.set(clientMessageId, { draft: content, attachments: pending, at: sentAt });
    const localTags = pending.map((a) => mediaTag(a.kind, a.name, a.uri)).join('\n');
    const localContent = pending.length > 0 ? (content ? `${localTags}\n\n${content}` : localTags) : content;
    const optimistic: MessageResponse = {
      id: optimisticId,
      room_id: project.room_id,
      sender_name: 'You',
      sender_type: 'human',
      content: localContent,
      created_at: new Date().toISOString(),
      pending: true,
    };
    animateNextLayout();
    setMessages((current) => [...current, optimistic]);

    let finalContent = content;
    if (pending.length > 0) {
      setUploadProgress({ id: optimisticId, value: 0 });
      try {
        const uploaded: { kind: PendingAttachment['kind']; name: string; url: string }[] = [];
        const total = pending.length;
        for (let i = 0; i < total; i++) {
          const cur = pending[i];
          try {
            uploaded.push(
              await uploadAttachment(cur, token, (frac) =>
                setUploadProgress({ id: optimisticId, value: (i + frac) / total }),
              ),
            );
          } catch (e) {
            // どのファイルで失敗したか分かるよう名前を付けて投げ直す
            throw e;
          }
        }
        const tags = uploaded.map((u) => mediaTag(u.kind, u.name, u.url)).join('\n');
        finalContent = content ? `${tags}\n\n${content}` : tags;
        // 楽観メッセージの中身をサーバーURLへ差し替え（以後の再生・サーバー整合用）。
        optimistic.content = finalContent;
        setMessages((current) =>
          current.map((m) => (m.id === optimisticId ? { ...m, content: finalContent } : m)),
        );
        setUploadProgress(null);
      } catch (error) {
        setUploadProgress(null);
        releaseSendSlot();
        setMessages((current) => current.filter((m) => m.id !== optimisticId));
        if (text === undefined) {
          setDraft(content);
          setAttachments(pending);
        }
        setTimelineRefs(sentTimelineRefs);
        if (isAuthError(error)) return;
        setAttachmentError(uploadError(error));
        return;
      }
    }

    setProjectActivity(project.id, 'Thinking...');

    let selectedProjectId = project.id;
    // Becomes true once the server has acked the message via the stream (echoes
    // it back as user_message, or starts replying / finishes). A fast-path for
    // "definitely saved" — but NOT required: the reconcile also checks the DB.
    let sent = false;
    // Set if the SSE throws. On its own this does NOT mean the send failed — the
    // reconcile verifies against the server before restoring the draft.
    let streamFailure: Error | null = null;
    // サーバーがエコーしてきた自分のメッセージ。followup_queued（追い連絡として
    // 受理）が来たときに、仮送信の基準時刻を取るのに使う。
    let echoedUserMsg: MessageResponse | null = null;

    // 送信のSSEはBearerだけで認証される（受信系と違いCookieに救われない）ので、
    // 失効済み/失効間近のトークンはここで先に更新してから送る。
    const sendToken = await ensureFreshAccessToken(token);

    try {
      await streamDanMessage(sendToken, finalContent, project.room_id, (event) => {
        if (event.created_project_id && event.created_project_id !== selectedProjectId) {
          const oldPid = selectedProjectId;
          selectedProjectId = event.created_project_id;
          // 送信枠を旧部屋から新部屋へ移す（サーバー側で部屋が差し替わる稀な
          // 経路）。旧部屋の枠を返し、新部屋の枠を確保して世代も取り直す。
          if (slotPid === oldPid && !sendSlotReleased) {
            releaseSendSlot();
            sendSlotReleased = false;
            slotPid = event.created_project_id;
            cancelGenAtSend = genOf(event.created_project_id);
            acquireSendSlot(event.created_project_id);
          }
          const handle = activeStreamsRef.current.get(clientMessageId);
          if (handle) handle.projectId = event.created_project_id;
          setCurrentProjectId(event.created_project_id);
          SecureStore.setItemAsync(PROJECT_KEY, event.created_project_id).catch(() => null);
        }

        // Is the user currently looking at the chat this stream belongs to? If
        // they navigated to another chat, we keep the stream running (so the
        // turn finishes + the reply is saved to the DB), but we DON'T touch the
        // visible message list — otherwise this chat's reply would leak into the
        // chat they're now viewing. The live timeline itself comes from the
        // server poll (pollRun), so it shows regardless of which chat is open.
        const viewing = currentProjectIdRef.current === selectedProjectId;

        if (event.type === 'process') {
          const step = event.step as { label?: string } | undefined;
          const label = (step?.label || '').trim();
          // 作業ラベルは部屋別 Map なので viewing に関係なく更新してよい
          // （表示側が現在の部屋の分だけを読む）。
          setProjectActivity(selectedProjectId, label || 'Thinking...');
          // Refetch the live run immediately for low latency (don't wait for the
          // 2.5s interval). Only when viewing this chat — otherwise the open
          // chat's own poll owns currentRun. The timeline renders from server state.
          // process イベントは連発するので、ここ起点の再取得は800msに1回まで
          // （同時リクエストの山がレスポンス順不同→ちらつきの温床になる）。
          const nowMs = Date.now();
          if (viewing && nowMs - lastProcessPollAtRef.current >= 800) {
            lastProcessPollAtRef.current = nowMs;
            void pollRun(token, selectedProjectId);
          }
        } else if (event.type === 'user_message' && isMessageResponse(event.message)) {
          sent = true;
          const incoming = event.message;
          echoedUserMsg = incoming;
          if (track && !track.saved) { track.saved = incoming; answer?.onSaved(incoming); }
          if (viewing) {
            setMessages((current) =>
              upsertMessage(
                current.filter((message) => message.id !== optimistic.id),
                incoming,
              ),
            );
          }
        } else if (event.type === 'followup_queued' || event.type === 'voice_call_routed') {
          // 作業中の追い連絡として、または通話中のダンへ渡された。どちらも届いている（並びは届いた時刻のまま）。
          sent = true;
          if (track) track.startSeen = true;
        } else if (event.type === 'ai_message' && isMessageResponse(event.message)) {
          sent = true;
          if (track) track.startSeen = true;
          const incoming = event.message;
          if (viewing) setMessages((current) => upsertMessage(current, incoming));
        } else if (event.type === 'done') {
          sent = true;
          setProjectActivity(selectedProjectId, null);
          if (viewing) {
            void pollRun(token, selectedProjectId);
          }
        } else if (event.type === 'cancelled') {
          // ターン中断（この端末または別端末からのキャンセル）。
          // エラー扱いにせず、後段の reconcile がサーバーの実状態を反映する。
          sent = true;
          setProjectActivity(selectedProjectId, null);
        }
      }, {
        clientMessageId,
        timelineRefs: sentTimelineRefs,
        answerTo,
        registerCancel: (close) => {
          activeStreamsRef.current.set(clientMessageId, {
            close,
            clientMessageId,
            optimisticId,
            draft: content,
            roomId: project!.room_id!,
            projectId: selectedProjectId,
          });
        },
      });
    } catch (error) {
      // Don't decide success/failure from the connection state — it's unreliable.
      // The SSE can drop AFTER the server already saved the message (reply still
      // arrives via the poll), or before the client ever sees the 200 even though
      // the POST was delivered. Deciding "failed" here is exactly what caused the
      // sent text to reappear in the input. Record the error and let the
      // server-truth reconcile below decide whether the message actually landed.
      streamFailure = error as Error;
    }

    // ストリーム決着＝その場で送信状態を解除する（Send固着の根治の核心）。
    // 以前はこの解除が下の reconcile（ネットワーク往復）の finally にあり、
    // reconcile のどれかの await が返ってこないと送信中フラグが永久に残った。
    // 解除はネットワークに依存しない同期処理だけで行い、reconcile は後段の
    // ベストエフォートに格下げする。
    activeStreamsRef.current.delete(clientMessageId);
    setUploadProgress(null);
    releaseSendSlot();

    // Reconcile from the server (the source of truth). Pull the saved messages
    // and check whether OUR message actually landed. Only treat it as a real
    // failure — and only then restore the draft — if the server has no record of
    // it. This is connection-state-independent, so a dropped SSE on an
    // already-saved message never resurrects the text in the input.
    try {
      // ユーザーがこの部屋の停止ボタンで中断した場合（＝この部屋のキャンセル
      // 世代が進んでいる）、後始末（楽観行の削除・入力欄への復元・サーバーへの
      // 取消依頼）は handleCancelTurn が済ませている。ここで reconcile すると
      // 「送信失敗」誤判定でアラートが出るのでスキップ。
      if (!slotPid || genOf(slotPid) !== cancelGenAtSend) return;
      const list = await refreshProjects(token).catch(() => projects);
      const nextProject =
        list.find((item) => item.id === selectedProjectId) ||
        list.find((item) => item.room_id === project?.room_id) ||
        project;
      const viewing = currentProjectIdRef.current === selectedProjectId;

      if (streamFailure && !sent && nextProject?.room_id) {
        // Stream errored and we never got a server ack: verify against the DB.
        // Retry once, since the DB write can briefly lag the SSE drop.
        const fetchMsgs = async () =>
          (
            await apiRequest<MessagesListResponse>(
              `/chat/rooms/${nextProject.room_id}/messages?limit=120`,
              {},
              token,
            ).catch(() => null)
          )?.messages ?? [];
        const isSaved = (msgs: MessageResponse[]) =>
          msgs.some((m) => m.sender_type === 'human' && m.content === finalContent);

        let serverMsgs = await fetchMsgs();
        if (!isSaved(serverMsgs)) {
          await new Promise((r) => setTimeout(r, 900));
          serverMsgs = await fetchMsgs();
        }
        const saved = isSaved(serverMsgs);
        if (saved) {
          // Safely on the server — show the truth, never restore the draft.
          if (viewing) setMessages(serverMsgs);
        } else {
          // Genuinely not saved — restore the text so nothing is lost (but don't
          // clobber a new message the user may have started typing meanwhile).
          if (viewing) setMessages((current) => current.filter((m) => m.id !== optimistic.id));
          setDraft((d) => (d ? d : content));
          if (isAuthError(streamFailure)) {
            // 認証切れによる送信失敗。リフレッシュできれば次の送信は通るので
            // 再送を促し、できなければ本当のセッション切れ＝ログイン画面へ。
            const renewed = await tryRefreshSession();
            if (renewed) {
              Alert.alert(ui("Send failed","送信できませんでした"), ui("Session refreshed. Please send again.","セッションを更新しました。もう一度送信してください。"));
            } else {
              onAuthFailure?.();
            }
          } else {
            Alert.alert(ui("Send failed","送信できませんでした"), streamFailure.message);
          }
        }
      } else if (viewing && nextProject?.id) {
        // Clean finish (or server-acked): pull the saved messages into view.
        await loadProjectMessages(token, nextProject.id);
      }
      // ターン完了後、タイトルが既定のままなら自動生成（Web版と同じ挙動）。
      if (nextProject?.id && nextProject?.room_id) {
        void maybeGenerateTitle(nextProject.id, nextProject.room_id);
      }
    } catch {
      // best-effort reconcile（送信状態は上で解除済み。ここで失敗しても
      // メッセージ一覧は開いているチャットの定期ポーリングが追いつかせる）
    }
  }

  // 停止ボタン（Web版のキャンセル・ターミナルのEsc相当）。定義: docs/current/chat-timeline-definition.md
  // ① この部屋の送信ストリームを閉じる ② サーバーに「止めて、ダンがまだ読んでいない自分のメッセージは取り消して」と
  // 頼む ③ サーバーが返した取り消し分だけを画面から消して入力欄に戻す。読んだかどうかを端末の時計や表示で推測しない
  // （以前は推測で、作業中の元メッセージを消したり、一瞬で止めたのに残ったりした）。
  async function handleCancelTurn() {
    if (!token) return;
    // 停止は「いま開いている部屋」のターンだけに効く。他の部屋で生きているストリームには触れない。
    const pid = currentProject?.id;
    if (!pid) return;
    const actives = Array.from(activeStreamsRef.current.values()).filter((stream) => stream.projectId === pid);
    // この部屋の世代を進める＝この部屋の各送信フローに「キャンセルが後始末を引き取った」と伝える。
    cancelGenRef.current.set(pid, genOf(pid) + 1);
    // サーバーが答えるまで、この部屋の run のポーリング結果は使わない。止めた run は以後も動いていない扱い。
    settledByStopRef.current.stoppingRoom = pid;
    if (currentRun?.id) settledByStopRef.current.runs.add(currentRun.id);
    pollRunSeqRef.current.applied = ++pollRunSeqRef.current.issued;
    const roomId = actives[0]?.roomId || currentProject?.room_id;
    const unsent = actives.find((stream) => messages.some((m) => m.id === stream.clientMessageId && m.pending));
    for (const stream of actives) {
      activeStreamsRef.current.delete(stream.clientMessageId);
      stream.close();
    }
    dropStreamingProject(pid);

    // 押した瞬間に画面を確定する（サーバーの答えを待つ1〜2秒に、古い表示と新しい表示が入れ替わっていた）。
    // サーバーと同じ決まりで予想する: ダンの最後の動き（作業の一歩・返事）より後の自分のメッセージ＝まだ読まれていない。
    const t = (iso: string) => new Date(iso).getTime() || 0;
    const lastDanMs = Math.max(
      0,
      ...runEvents.filter((e) => e.run_id === currentRun?.id).map((e) => t(e.created_at)),
      ...messages.filter((m) => m.sender_type === 'ai' && m.ai_context?.turn_id).map((m) => t(m.created_at)),
    );
    const predicted = messages.filter(
      (m) => m.sender_type === 'human' && !(m.content || '').startsWith('🎙') && (m.pending || t(m.created_at) > lastDanMs),
    );
    const restoreOf = (id: string, content: string | null | undefined) => {
      const sentHere = sentInputsRef.current.get(id);
      return sentHere ? { text: sentHere.draft, attachments: sentHere.attachments } : splitMediaTags(content ?? '');
    };
    const draftBefore = draft;
    const attachmentsBefore = attachments;
    const withdrawLocally = (rows: Array<{ id: string; content?: string | null }>, baseDraft: string, baseAttachments: PendingAttachment[]) => {
      const restored = rows.map((r) => restoreOf(r.id, r.content));
      const nextDraft = [baseDraft, ...restored.map((r) => r.text)].filter((x) => x && x.trim()).join('\n');
      const nextAttachments = [...baseAttachments, ...restored.flatMap((r) => r.attachments)];
      for (const r of rows) settledByStopRef.current.messages.add(r.id);
      const ids = new Set(rows.map((r) => r.id));
      setMessages((current) => current.filter((m) => !ids.has(m.id)));
      setDraft(nextDraft);
      setAttachments(nextAttachments);
      return { nextDraft, nextAttachments };
    };
    setCurrentRun(null);
    setRunEvents([]);
    const shown = predicted.length > 0 ? withdrawLocally(predicted, draftBefore, attachmentsBefore) : null;

    if (!roomId) return;
    let withdrawn: Array<{ id: string; content: string | null }> | null = null;
    try {
      const res = await apiRequest<{ withdrawn?: Array<{ id: string; content: string | null }> }>(
        '/chat/dan/cancel',
        {
          method: 'POST',
          body: JSON.stringify({
            session_id: roomId,
            withdraw_unread: true,
            ...(unsent ? { cancelled_user_message_id: unsent.clientMessageId, cancelled_user_message_text: unsent.draft } : {}),
          }),
        },
        token,
      );
      withdrawn = res?.withdrawn ?? [];
    } catch {
      withdrawn = null;   // 届かなかった: 予想のまま（次の読み込みでサーバーの状態に合わせる）
    }
    settledByStopRef.current.stoppingRoom = '';
    if (withdrawn) {
      // サーバーの答えが予想と違った時だけ直す（まれ: ダンが実は読んでいた／ほかにも未読があった）
      const server = new Set(withdrawn.map((w) => w.id));
      const keptByServer = predicted.filter((m) => !server.has(m.id));
      const extra = withdrawn.filter((w) => !predicted.some((m) => m.id === w.id));
      if (keptByServer.length > 0) {
        for (const m of keptByServer) settledByStopRef.current.messages.delete(m.id);
        setMessages((current) => [...current, ...keptByServer.filter((m) => !m.pending)]);
        const rest = predicted.filter((m) => server.has(m.id));
        // 入力欄が戻したままなら、サーバーが取り消した分だけに直す（その後に打った文字は触らない）
        setDraft((d) => (shown && d === shown.nextDraft ? [draftBefore, ...rest.map((m) => restoreOf(m.id, m.content).text)].filter((x) => x && x.trim()).join('\n') : d));
        setAttachments((a) => (shown && a === shown.nextAttachments ? [...attachmentsBefore, ...rest.flatMap((m) => restoreOf(m.id, m.content).attachments)] : a));
      }
      if (extra.length > 0) {
        for (const w of extra) settledByStopRef.current.messages.add(w.id);
        const ids = new Set(extra.map((w) => w.id));
        setMessages((current) => current.filter((m) => !ids.has(m.id)));
        const more = extra.map((w) => restoreOf(w.id, w.content));
        setDraft((d) => [d, ...more.map((r) => r.text)].filter((x) => x && x.trim()).join('\n'));
        setAttachments((a) => [...a, ...more.flatMap((r) => r.attachments)]);
      }
      for (const w of withdrawn) sentInputsRef.current.delete(w.id);
    }
    // 「停止しました」など、サーバーが置いたものを取り込む
    void loadProjectMessages(token, pid);
  }

  // タイムライン一覧（その部屋の制作エディタのコンテンツ）を開く。
  async function openTimelineSheet() {
    setTimelineSheetOpen(true);
    if (timelineChoices || timelineLoading || !token || !currentProject?.room_id) return;
    setTimelineLoading(true);
    try {
      const rows = await apiRequest<Array<{ id: string; title?: string; updated_at?: string }>>(
        `/production-assets/contents?room_id=${encodeURIComponent(currentProject.room_id)}`,
        {},
        token,
      );
      setTimelineChoices(
        (Array.isArray(rows) ? rows : []).map((row) => ({
          content_id: String(row.id),
          title: String(row.title || ui("Untitled timeline","無題のタイムライン")),
          updated_at: row.updated_at,
        })),
      );
    } catch {
      setTimelineChoices([]);
    } finally {
      setTimelineLoading(false);
    }
  }

  async function handleRefreshProjectList() {
    if (!token) return;
    // 更新中の丸い表示は、本人が一覧を引っぱった時だけ（裏の更新では出さない）
    setPullRefreshing(true);
    await refreshProjects(token).catch((error) => {
      if (isAuthError(error)) return;
      Alert.alert(ui("Refresh failed","更新できませんでした"), String((error as Error).message));
    }).finally(() => setPullRefreshing(false));
  }

  function artifactUrl(artifact: ChatArtifactResponse): string | null {
    return cleanArtifactUrl(artifact);
  }

  // ダンの画面をスマホのブラウザで開く。ログインの画面を出さないよう、入館証を付けて開く。
  async function openSignedIn(url: string) {
    if (token && needsDanSignIn(url)) {
      const fresh = await ensureFreshAccessToken(token);
      const refresh = await SecureStore.getItemAsync(REFRESH_TOKEN_KEY).catch(() => null);
      const entered = await signedInBrowserUrl(API_BASE_URL, fresh, refresh, url);
      if (entered) { openUrl(entered); return; }
    }
    openUrl(url);
  }

  async function openPrivateArtifact() {
    if (!token) return;
    try { openUrl(await privateArtifactUrl(API_BASE_URL, await ensureFreshAccessToken(token))); }
    catch (error) { Alert.alert('運用室を開けませんでした', (error as Error).message); }
  }

  // アプリ内の画面にも入館証を渡し、同じアカウントで開く。
  async function openSignedInView(path: string, title: string, mode?: 'editor' | 'home-voice') {
    const shown = `${API_BASE_URL}${path}`;
    let target = shown;
    if (token) {
      const fresh = await ensureFreshAccessToken(token).catch(() => token);
      const refresh = await SecureStore.getItemAsync(REFRESH_TOKEN_KEY).catch(() => null);
      target = (await signedInBrowserUrl(API_BASE_URL, fresh, refresh, path)) || shown;
    }
    if (mode === 'home-voice') {
      if (screenRef.current !== 'projects' || AppState.currentState !== 'active' || voiceRef.current.roomId) return;
      if (target === shown) {
        Alert.alert('Gemini 4 Live', ui('Could not open your signed-in call. Try again.', '通話画面にログインできませんでした。もう一度長押ししてください。'));
        return;
      }
    }
    setArtifactView({ title, url: target, shown, editor: mode === 'editor', homeVoice: mode === 'home-voice', fromCollab: screen === 'collabChat' });
    setScreen('artifact');
  }

  function openGeminiCall(roomId: string, fromHome = false) {
    if (voice.roomId) {
      Alert.alert('Gemini 4 Live', ui('Finish the current call first.', '今の通話を終了してから長押ししてください。'));
      return;
    }
    return openSignedInView('/voice-draft?room=' + encodeURIComponent(roomId) + '&model=gemini',
      'Gemini 4 Live', fromHome ? 'home-voice' : undefined);
  }

  function openEditor(url: string) {
    return openSignedInView(editorPath(url), ui('Studio', '制作'), 'editor');
  }

  const openVoiceProposal = (id: string) => openSignedInView(
    '/voice-draft?proposal=' + encodeURIComponent(id), ui('Voice draft', '声で下書きを直す'));

  function handleOpenEditor() {
    const roomId = currentProject?.room_id;
    if (!roomId) return;
    void openEditor(`${API_BASE_URL}/production-workspace?room_id=${encodeURIComponent(roomId)}`);
  }

  function handleOpenArtifact(artifact: ChatArtifactResponse) {
    const url = artifactUrl(artifact);
    if (!url) {
      // A tab may appear a moment before the background deployment has been
      // promoted. Refresh the factual state, but never open a guessed URL.
      if (token && currentProjectId) void refreshArtifacts(token, currentProjectId);
      Alert.alert(ui("Preparing preview","公開準備中"), ui("This file is not ready to open. Please try again shortly.","この成果物は公開先を準備しています。少し待ってからもう一度開いてください。"));
      return;
    }
    if (isXOperation(url)) { void openPrivateArtifact(); return; }
    setArtifactView({
      title: artifact.label || artifact.slug || 'Artifact',
      url,
    });
    setScreen('artifact');
  }

  const chatMedia = useMemo(()=>uniqueMedia([...messages].sort((a,b)=>a.created_at.localeCompare(b.created_at)).flatMap(message=>{
    const parsed=parseRichContent(message.content||'');
    const items:GalleryItem[]=[...parsed.images.map(url=>({url,kind:'image' as const})),...parsed.videos.map(v=>({url:v.url,name:v.name,kind:'video' as const}))];
    for(const part of parsed.parts){if(part.kind==='link'&&isDanFile(part.url)){const kind=mediaKind(part.url);if(kind)items.push({url:part.url,kind,name:part.label})}}
    return items;
  })),[messages]);

  const handleOpenMessageUrl = useCallback((url: string) => {
    const normalized = normalizeUrl(url);
    if (isXOperation(normalized)) { void openPrivateArtifact(); return; }
    // アプリの中で開く（画像・動画を読む）のはダンのファイルだけ。外の画像・動画はブラウザで開く（isDanFile の説明）
    if(isDanFile(normalized)&&(mediaKind(normalized)||chatMedia.some(x=>x.url===normalized))){openChatMedia(normalized,mediaKind(normalized)||chatMedia.find(x=>x.url===normalized)?.kind||'image');return;}
    if (isVoiceDraftUrl(normalized)) {
      const page = new URL(normalized);
      void openSignedInView(page.pathname + page.search + page.hash, ui('Voice draft', '声で下書きを直す'));
      return;
    }
    if (isScriptUrl(normalized)) {
      const page = new URL(normalized);
      void openSignedInView(page.pathname + page.search, ui('Script', '台本室'));
      return;
    }
    if (isEditorUrl(normalized)) { void openEditor(normalized); return; }
    if (isArtifactUrl(normalized)) {
      setArtifactView({
        title: artifactTitleFromUrl(normalized),
        url: normalized,
      });
      setScreen('artifact');
      return;
    }
    void openSignedIn(normalized);
  }, [chatMedia, token]);
  handleOpenMessageUrlRef.current = handleOpenMessageUrl;

  function handleBackToProjects() {
    setScreen('projects');
    setDrawerOpen(false);
  }

  if (auth.status === 'checking') {
    return (
      <SafeAreaView style={styles.centerScreen}>
        <StatusBar style="dark" />
        <ActivityIndicator color="#162e27" />
        <Text style={styles.mutedText}>{ui("Loading Done","Doneを読み込み中")}</Text>
      </SafeAreaView>
    );
  }

  if (auth.status === 'signed_out') {
    return (
      <SafeAreaView style={styles.screen}>
        <StatusBar style="dark" />
        <AppUpdateBanner update={appUpdate} />
        <KeyboardAvoidingView
          behavior={Platform.OS === 'ios' ? 'padding' : undefined}
          style={styles.loginWrap}
        >
          <View style={styles.brandMark}>
            <Text style={styles.brandMarkText}>D</Text>
          </View>
          <Text style={styles.title}>Done</Text>
          <Text style={styles.subtitle}>{ui("From conversation to action, with Done.","相談から実行まで、いつものDanと。")}</Text>

          <View style={styles.form}>
            <TextInput
              autoCapitalize="none"
              autoCorrect={false}
              keyboardType="email-address"
              onChangeText={setEmail}
              placeholder={ui("Email","メールアドレス")}
              placeholderTextColor="#59685f"
              style={styles.input}
              textContentType="emailAddress"
              value={email}
            />
            <TextInput
              onChangeText={setPassword}
              placeholder={ui("Password","パスワード")}
              placeholderTextColor="#59685f"
              secureTextEntry
              style={styles.input}
              textContentType="password"
              value={password}
            />
            <Pressable
              disabled={loginBusy}
              onPress={handleLogin}
              style={({ pressed }) => [
                styles.primaryButton,
                (pressed || loginBusy) && styles.buttonPressed,
              ]}
            >
              {loginBusy ? (
                <ActivityIndicator color="#111" />
              ) : (
                <Text style={styles.primaryButtonText}>{ui("Log in","ログイン")}</Text>
              )}
            </Pressable>
          </View>
        </KeyboardAvoidingView>
      </SafeAreaView>
    );
  }

  const hub = projects.find(project => project.metadata?.role === 'command_center');
  const startHubVoice = () => { if (hub?.room_id && token) voice.start({roomId:hub.room_id,chatTitle:'Done',apiBase:API_BASE_URL,token}); };
  pinTapRef.current = () => { if (hub?.room_id && token && !voice.roomId) voice.start({roomId:hub.room_id,chatTitle:'Done',apiBase:API_BASE_URL,token,audioEndpoint:'pin'}); };
  if (hub?.room_id && hubSavedRef.current !== hub.room_id) { hubSavedRef.current = hub.room_id; void SecureStore.setItemAsync(HUB_KEY, hub.room_id).catch(() => {}); }
  if (pinTapPendingRef.current) console.info('DanStart pin tap waiting', !!hub?.room_id, !!token);
  if (pinTapPendingRef.current && hub?.room_id && token) { pinTapPendingRef.current = false; setTimeout(() => pinTapRef.current(), 0); }

  if (screen === 'projects' || screen === 'collab') {
    const showUpdate = appUpdate.phase !== 'none';
    return <View style={{flex:1}}>{showUpdate ? <View style={{backgroundColor:'#fbfaf7'}}><AppUpdateBanner update={appUpdate} topInset={insets.top}/></View> : null}<DoneDashboard projects={projects} running={streamingProjects} loading={pullRefreshing || (loadingProjects && projects.length === 0)}
      top={showUpdate ? 0 : insets.top} bottom={insets.bottom} onVoice={startHubVoice}
      onGeminiVoice={()=>{ if (hub?.room_id && token) void openGeminiCall(hub.room_id, true); }} onProject={id=>void handleSelectProject(id)}
      onNew={()=>void handleNewProject()} onSettings={()=>setScreen('settings')} tab={screen==='collab'?'collab':dashboardTab} onTab={tab=>{setDashboardTab(tab);setScreen('projects')}} collab={<CollabRoomsScreen request={collabRequest} topInset={0} onOpenRoom={room=>{setCollabRoom({id:room.id,title:room.title});setScreen('collabChat')}}/>}
      onMenu={item=>{const project=projects.find(x=>x.id===item.id);if(project)handleProjectLongPress(project)}}
      onRefresh={handleRefreshProjectList}
    /><ProjectActionSheet sheet={actionSheet} insetsBottom={insets.bottom} onClose={()=>setActionSheet(null)}
      onPin={project=>{setActionSheet(null);void handleTogglePin(project)}}
      onRequestDelete={project=>setActionSheet({project,mode:'confirm-delete'})}
      onConfirmDelete={project=>{setActionSheet(null);void handleDeleteProject(project)}}/></View>;
  }

  if (screen === 'collabChat' && collabRoom) {
    return (
      <View style={styles.screen}>
        <StatusBar style="dark" />
        <CollabChatScreen
          onVoiceEdit={openVoiceProposal}
          request={collabRequest}
          apiBase={API_BASE_URL}
          token={token ?? null}
          roomId={collabRoom.id}
          roomTitle={collabRoom.title}
          topInset={insets.top + 8}
          bottomInset={insets.bottom}
          onBack={() => setScreen('collab')}
        />
      </View>
    );
  }

  if (screen === 'pinebudsReading') return <PineBudsReadingScreen request={collabRequest} inset={insets.top} onClose={() => setScreen('settings')} />;

  if (screen === 'settings') {
    return (
      <View style={styles.screen}>
        <StatusBar style="dark" />
        <View style={[styles.appBar, { paddingTop: insets.top + 8 }]}>
          <Pressable
            onPress={() => setScreen('projects')}
            accessibilityRole="button" accessibilityLabel={ui('Back','戻る')}
            hitSlop={10}
            style={({ pressed }) => [styles.appBarIconButton, pressed && styles.buttonPressed]}
          >
            <Ionicons name="chevron-back" size={26} color="#162e27" />
          </Pressable>
          <View style={styles.appBarTitleBlockCenter}>
            <Text style={styles.appBarTitleSingle}>{ui("Settings","設定")}</Text>
          </View>
          <View style={styles.appBarIconButton} />
        </View>

        <ScrollView contentContainerStyle={{ paddingBottom: insets.bottom + 32 }}>
          <Text style={styles.settingsSectionLabel}>{ui('LANGUAGE','表示言語')}</Text>
          <View style={styles.settingsCard}>{(['en','ja'] as const).map(value=><Pressable key={value} accessibilityRole="radio" accessibilityState={{checked:language===value}} onPress={()=>void setUiLanguage(value).catch(()=>Alert.alert(ui('Could not save language','表示言語を保存できませんでした')))} style={styles.settingsRow}><Text style={[styles.settingsRowLabel,{flex:1}]}>{value==='en'?'English':'日本語'}</Text>{language===value&&<Ionicons name="checkmark" size={22} color="#245e49"/>}</Pressable>)}</View>
          <Text style={styles.settingsSectionLabel}>{ui('RECORDING','記録')}</Text>
          <View style={styles.settingsCard}>
            <Pressable
              onPress={handleTogglePhoneRecord}
              style={({ pressed }) => [styles.settingsRow, pressed && styles.buttonPressed]}
            >
              <View style={styles.settingsRowMain}>
                <Text style={styles.settingsRowLabel}>{ui("Record with this phone","スマホで記録")}</Text>
                <Text style={styles.settingsRowValue}>{phoneRecord ? ui('On','オン') : ui('Off','オフ')}</Text>
              </View>
              <Ionicons name={phoneRecord ? 'mic' : 'mic-off-outline'} size={20} color={phoneRecord ? '#245e49' : '#59685f'} />
            </Pressable>
            <View style={styles.settingsRowHint}>
              <Text style={styles.settingsHintText}>
                {ui("Until the pin is worn: this phone's microphone keeps the parts of the day where someone speaks, and Dan writes them down. It pauses while the pin is linked and during calls.","ピンを付けるまでの間、スマホのマイクで声のある所だけを記録し、ダンが文字にします。ピンがつながっている間と通話中は止まります。")}</Text>
            </View>
          </View>

          {NativeModules.PineBudsReading?.supported && <View style={styles.settingsCard}><Pressable accessibilityRole="button" style={styles.settingsRow} onPress={() => setScreen('pinebudsReading')}><Text style={styles.settingsRowLabel}>ヒソヒソ声の読み上げ</Text><Ionicons name="chevron-forward" size={20} color="#245e49"/></Pressable></View>}
          <Text style={styles.settingsSectionLabel}>{ui("ACCOUNT","アカウント")}</Text>
          <View style={styles.settingsCard}>
            <View style={styles.settingsRow}>
              <View style={styles.settingsRowMain}>
                <Text style={styles.settingsRowLabel}>{ui("Name","名前")}</Text>
                <Text style={styles.settingsRowValue} numberOfLines={1}>
                  {user?.display_name || '—'}
                </Text>
              </View>
            </View>
            <View style={styles.settingsRowDivider} />
            <View style={styles.settingsRow}>
              <View style={styles.settingsRowMain}>
                <Text style={styles.settingsRowLabel}>{ui("Email","メールアドレス")}</Text>
                <Text style={styles.settingsRowValue} numberOfLines={1}>
                  {user?.email || '—'}
                </Text>
              </View>
            </View>
          </View>

          <Text style={styles.settingsSectionLabel}>{ui("AUTHENTICATION","認証")}</Text>
          <View style={styles.settingsCard}>
            <Pressable
              onPress={handleToggleSmsForwarding}
              style={({ pressed }) => [styles.settingsRow, pressed && styles.buttonPressed]}
            >
              <View style={styles.settingsRowMain}>
                <Text style={styles.settingsRowLabel}>{ui("SMS OTP forwarding","SMS認証コードの転送")}</Text>
                <Text style={styles.settingsRowValue}>{smsForwardingStatus === 'On' ? ui('On','オン') : ui('Off','オフ')}</Text>
              </View>
              <Ionicons
                name={smsForwardingStatus === 'On' ? 'shield-checkmark' : 'shield-outline'}
                size={20}
                color={smsForwardingStatus === 'On' ? '#245e49' : '#59685f'}
              />
            </Pressable>
            <View style={styles.settingsRowDivider} />
            <Pressable
              onPress={handleToggleAllSms}
              style={({ pressed }) => [styles.settingsRow, pressed && styles.buttonPressed]}
            >
              <View style={styles.settingsRowMain}>
                <Text style={styles.settingsRowLabel}>SMSを全部ダンに読ませる</Text>
                <Text style={styles.settingsRowValue}>{allSms ? 'オン' : 'オフ'}</Text>
              </View>
              <Ionicons name={allSms ? 'mail-open' : 'mail-outline'} size={20} color={allSms ? '#245e49' : '#59685f'} />
            </Pressable>
            <View style={styles.settingsRowHint}>
              <Text style={styles.settingsHintText}>
                オンにすると、認証コード以外のSMSもダンが読み、知らせた方がいいものだけをチャットで伝えます。
              </Text>
            </View>
            <View style={styles.settingsRowDivider} />
            <View style={styles.settingsRowHint}>
              <Text style={styles.settingsHintText}>
                {ui("Android APK only. If forwarding fails, Dan keeps the browser open and asks you for the code.","転送に失敗した場合は、Doneが認証コードの入力を求めます。")}</Text>
            </View>
          </View>

          <Text style={styles.settingsSectionLabel}>{ui("NOTIFICATIONS","通知")}</Text>
          <View style={styles.settingsCard}>
            <Pressable
              onPress={handleToggleNotifications}
              style={({ pressed }) => [styles.settingsRow, pressed && styles.buttonPressed]}
            >
              <View style={styles.settingsRowMain}>
                <Text style={styles.settingsRowLabel}>{ui("Push notifications","プッシュ通知")}</Text>
                <Text style={styles.settingsRowValue}>{notificationStatus === 'On' ? ui('On','オン') : ui('Off','オフ')}</Text>
              </View>
              <Ionicons
                name={notificationStatus === 'On' ? 'notifications' : 'notifications-off-outline'}
                size={20}
                color={notificationStatus === 'On' ? '#245e49' : '#59685f'}
              />
            </Pressable>
            <View style={styles.settingsRowDivider} />
            <View style={styles.settingsRowHint}>
              <Text style={styles.settingsHintText}>
                {ui("Tap to toggle. iOS/Android system permission is requested on first enable.","初回はOSの通知許可を求めます。")}</Text>
            </View>
          </View>

          <Text style={styles.settingsSectionLabel}>{ui("SESSION","セッション")}</Text>
          <View style={styles.settingsCard}>
            <Pressable
              onPress={handleLogout}
              style={({ pressed }) => [styles.settingsRow, pressed && styles.buttonPressed]}
            >
              <Text style={styles.settingsDangerLabel}>{ui("Log out","ログアウト")}</Text>
              <Ionicons name="log-out-outline" size={20} color="#ff5a3d" />
            </Pressable>
          </View>

          <Text style={styles.settingsFootnote}>Done · v1.0.28</Text>
        </ScrollView>
      </View>
    );
  }

  if (screen === 'artifact' && artifactView) {
    // 帯を隠した後に残るのはカメラの穴（display cutout）の分だけ。その分は黒い余白にして、映像の上のボタンが穴に隠れないようにする。
    const editorFrame = {
      backgroundColor: '#000',
      paddingTop: safeInsets.top,
      paddingLeft: safeInsets.left,
      paddingRight: safeInsets.right,
      paddingBottom: keyboardHeight,
    };
    return (
      <View style={[styles.screen, artifactView.editor ? editorFrame : isScriptUrl(artifactView.shown || '') ? { paddingBottom: Math.max(keyboardHeight, insets.bottom) } : null]}>
        <StatusBar style={artifactView.editor ? 'light' : 'dark'} hidden={!!artifactView.editor} />
        {/* エディターは縦でも横でも、上の題の帯と時計の帯を出さず、映像・タイムライン・チャットで画面を全部使う
            （戻るはエディターの中の「戻る」かスマホの戻る操作）。カメラの穴の分だけ黒く空ける。 */}
        {artifactView.editor ? null : (
        <View style={[styles.appBar, { paddingTop: insets.top + 8 }]}>
          <Pressable
            onPress={() => setScreen(artifactView.homeVoice ? 'projects' : artifactView.fromCollab ? 'collabChat' : currentProject ? 'chat' : 'projects')}
            hitSlop={10}
            style={({ pressed }) => [styles.appBarIconButton, pressed && styles.buttonPressed]}
          >
            <Ionicons name="chevron-back" size={26} color="#162e27" />
          </Pressable>
          <View style={styles.appBarTitleBlockCenter}>
            <Text style={styles.appBarTitleSingle} numberOfLines={1}>
              {artifactView.title}
            </Text>
            <Text style={styles.appBarSubtitle} numberOfLines={1}>
              {artifactView.shown || artifactView.url}
            </Text>
          </View>
          <Pressable
            onPress={() => void openSignedIn(artifactView.shown || artifactView.url)}
            hitSlop={10}
            style={({ pressed }) => [styles.appBarIconButton, pressed && styles.buttonPressed]}
          >
            <Ionicons name="open-outline" size={22} color="#162e27" />
          </Pressable>
        </View>
        )}
        {artifactView.shown && isVoiceDraftUrl(artifactView.shown) ? (
          <VoiceDraftView key={artifactView.url} entry={artifactView.url} page={artifactView.shown} startGemini={artifactView.homeVoice} />
        ) : <WebView
          source={{ uri: artifactView.url }}
          startInLoadingState
          // 制作の画面では、写真・動画の添付（ファイル選択とカメラ）と「音声」のマイクを使う。
          // ファイル選択は react-native-webview が Android の選択画面を開く。マイクはアプリの許可がある時だけ渡す。
          allowFileAccess={!!artifactView.editor}
          mediaCapturePermissionGrantType={artifactView.editor ? 'grant' : 'prompt'}
          mediaPlaybackRequiresUserAction={false}
          allowsInlineMediaPlayback
          domStorageEnabled
          javaScriptEnabled
          setSupportMultipleWindows={false}
          style={styles.webView}
          renderLoading={() => (
            <View style={styles.webViewLoading}>
              <ActivityIndicator color="#162e27" />
            </View>
          )}
        />}
      </View>
    );
  }

  return (
    <View style={styles.screen}>
      <StatusBar style="dark" />
      <KeyboardAvoidingView
        behavior={Platform.OS === 'ios' ? 'padding' : 'height'}
        keyboardVerticalOffset={Platform.OS === 'ios' ? 8 : 0}
        enabled={Platform.OS === 'ios' || keyboardShown}
        style={styles.chatWrap}
      >
        <View
          style={[styles.appBar, styles.chatAppBar, { paddingTop: insets.top + 2 }]}
          onLayout={(e) => setChatBarHeight(e.nativeEvent.layout.height)}
        >
          <Pressable
            onPress={handleBackToProjects}
            accessibilityRole="button"
            accessibilityLabel={ui("Back to projects","プロジェクト一覧に戻る")}
            hitSlop={10}
            style={({ pressed }) => [styles.appBarBackButton, pressed && styles.buttonPressed]}
          >
            <Ionicons name="chevron-back" size={26} color="#162e27" />
          </Pressable>
          <View style={styles.appBarTitleBlockCenter}>
            <Text style={styles.appBarTitleSingle} numberOfLines={1}>
              {headerTitle}
            </Text>
            {currentProject?.room_id && token ? (
              <ChatModelPicker
                key={currentProject.room_id}
                roomId={currentProject.room_id}
                disabled={streamingProjects.includes(currentProject.id)}
                request={requestRoomModel}
              />
            ) : null}
          </View>
          <View style={styles.appBarRight}>
            {/* 新しい版があれば、チャットの上に段を足さずアプリバーの印にする。押すと更新が始まる。 */}
            {appUpdate.phase === 'ready' && appUpdate.latest ? (
              <Pressable
                onPress={appUpdate.start}
                accessibilityRole="button"
                accessibilityLabel={ui(`Update to ${appUpdate.latest.version_name}`, `新しい版 ${appUpdate.latest.version_name} に更新する`)}
                hitSlop={6}
                style={({ pressed }) => [styles.appBarIconButton, styles.chatAppBarIcon, pressed && styles.buttonPressed]}
              >
                <Ionicons name="arrow-up-circle" size={24} color="#1d6b57" />
                <View style={styles.chatBarDot} />
              </Pressable>
            ) : null}
            {currentProject?.room_id ? (
              <Pressable
                onPress={handleOpenEditor}
                accessibilityRole="button"
                accessibilityLabel={ui('Open the studio editor', '制作（動画のエディター）を開く')}
                hitSlop={6}
                style={({ pressed }) => [styles.appBarIconButton, styles.chatAppBarIcon, pressed && styles.buttonPressed]}
              >
                <Ionicons name="film-outline" size={22} color="#162e27" />
              </Pressable>
            ) : null}
            {artifacts.length > 0 ? (
              <Pressable
                onPress={() => (artifacts.length === 1 ? handleOpenArtifact(artifacts[0]) : setArtifactSheetOpen(true))}
                accessibilityRole="button"
                accessibilityLabel={artifacts.length === 1
                  ? ui(`Open ${artifacts[0].label || artifacts[0].slug || 'artifact'}`, `${artifacts[0].label || artifacts[0].slug || '成果物'}を開く`)
                  : ui(`Artifacts ${artifacts.length}`, `成果物 ${artifacts.length}件`)}
                hitSlop={6}
                style={({ pressed }) => [styles.appBarIconButton, styles.chatAppBarIcon, pressed && styles.buttonPressed]}
              >
                <Ionicons name="browsers-outline" size={22} color="#162e27" />
                {artifacts.length > 1 ? (
                  <View style={styles.chatBarCount}>
                    <Text style={styles.chatBarCountText}>{artifacts.length}</Text>
                  </View>
                ) : null}
              </Pressable>
            ) : null}
            {currentProject?.id && token ? (
              <ParallelJobsBar
                variant="icon"
                dropdownTop={chatBarHeight}
                projectId={currentProject.id}
                request={(path, init) => apiRequest(path, init, token)}
                onShowMessage={(id) => {
                  if (!messages.some((m) => m.id === id)) return false;
                  setHighlightId(id);
                  setPendingJumpId(id);
                  return true;
                }}
              />
            ) : null}
            <Pressable
              onPress={() => setSearchOpen(true)}
              accessibilityRole="button"
              accessibilityLabel={ui("Search this chat","この会話を検索")}
              hitSlop={10}
              style={({ pressed }) => [styles.appBarIconButton, styles.chatAppBarIcon, pressed && styles.buttonPressed]}
            >
              <Ionicons name="search" size={22} color="#162e27" />
            </Pressable>
          </View>
        </View>
        {/* 落としている間と、本人の操作が要る時（提供元の許可・インストール）だけ1枚出す。 */}
        {appUpdate.phase !== 'ready' ? <AppUpdateBanner update={appUpdate} /> : null}

        {/* キャッシュを即描画しつつ裏で最新を取得している間の控えめな表示。
            これが無いと「古い状態」が確定情報に見える（実際は更新中）。 */}
        {/* 取得中の表示は出さない（LINE と同じ）: 手元の写しを出したまま、最新は届いたら差し替えるだけ。 */}

        {loadingMessages && messages.length === 0 && !showLiveTurn ? (
          <View style={styles.centerPanel}>
            <ActivityIndicator color="#162e27" />
            <Text style={styles.mutedText}>{ui("Loading history","履歴を読み込み中")}</Text>
          </View>
        ) : messages.length === 0 && !showLiveTurn ? (
          <View style={styles.centerPanel}>
            <Text style={styles.emptyTitle}>Done</Text>
            <Text style={styles.mutedText}>{ui("Write a message","メッセージを入力してください")}</Text>
          </View>
        ) : (
          <KeepInPlace.Provider value={keepInPlace}>
          <ShapeRoomContext.Provider value={shapeRoom}>
          <FlatList
            contentContainerStyle={styles.messageList}
            data={chatListItems}
            onScroll={(e) => { listOffsetRef.current = e.nativeEvent.contentOffset.y; }}
            scrollEventThrottle={32}
            initialNumToRender={14}
            inverted
            keyExtractor={(item) => item.key}
            maxToRenderPerBatch={8}
            ref={listRef}
            // 画面外行のクリップ/再利用は Android の文字選択と相性が最悪で、
            // 初回長押しに複数メッセージへ選択がぐちゃぐちゃに飛び散る
            // （クリップされた行の TextView に選択状態が残ったまま再利用される）。
            // 吹き出し内の直接なぞり選択を成立させるため明示的に無効化する。
            removeClippedSubviews={false}
            // inverted なので「末尾」= 画面上端（一番古い行）。そこまで来たら遡って取る。
            onEndReached={loadOlderMessages}
            onEndReachedThreshold={0.5}
            renderItem={({ item }) => {
              // Live in-progress turn: render the timeline as it builds with a
              // spinner, like the web chat's live view. Tool steps start
              // COLLAPSED even while live（「〇件の作業」タップで開ける — Webと
              // 同じ挙動）. Anchored chronologically — a follow-up message sent
              // mid-run stays BELOW the work that happened before it.
              if (item.kind === 'typing') {
                // 考え中・作業中は状態なので、常に一番下に3つの点だけ（定義 2）。
                return (
                  <View style={[styles.messageBubble, styles.aiBubble, styles.typingBubble]}>
                    {!SHOW_WORK ? (
                      <LiveLineView live={item.live || []} startedAt={item.startedAt} />
                    ) : (
                      <>
                        <TypingDots color="#7a8f86" />
                        {typingLabel ? (
                          <Text style={styles.typingLabel} numberOfLines={1}>
                            {typingLabel.split('\n')[0]}
                          </Text>
                        ) : null}
                      </>
                    )}
                  </View>
                );
              }
              if (item.kind === 'live') {
                return (
                  <View style={[styles.messageBubble, styles.aiBubble, styles.wideBubble]}>
                    <View style={styles.messageMetaRow}>
                      <Text style={styles.messageSender}>Done</Text>
                    </View>
                    {item.blocks.length > 0 ? (
                      <AiTurnBlocks blocks={item.blocks} mine={false} live startedMs={item.sortMs} onOpenUrl={handleOpenMessageUrl} onPlayVideo={openChatMedia} />
                    ) : null}
                    {item.typing && !SHOW_WORK ? (
                      // 一番下の作業ログの吹き出しの中に、3つの点と今していること・秒数（押すと作業の一覧が開く）
                      <View style={{ marginTop: 4 }}>
                        <LiveLineView live={item.live || []} startedAt={item.startedAt} />
                      </View>
                    ) : item.typing ? (
                      // 一番下の作業ログの吹き出しの中に、考え中の3つの点と今していること（吹き出しを2つにしない）
                      <View style={styles.typingInline}>
                        <TypingDots color="#7a8f86" />
                        {typingLabel && (!SHOW_WORK || !item.blocks.some((b) => b.type === 'tool')) ? (
                          <Text style={styles.typingLabel} numberOfLines={1}>
                            {typingLabel.split('\n')[0]}
                          </Text>
                        ) : null}
                      </View>
                    ) : null}
                  </View>
                );
              }
              const msg = item.msg;
              // ダンのリアクション応答（👍のみ）: 吹き出しにせず、直前の自分の
              // メッセージに押されたLINE風リアクションとして右寄せの小さな
              // スタンプで描画する（Web版 project-chat-panel と同じ規約）。
              if (msg.sender_type === 'ai' && (msg.content || '').trim() === '👍') {
                return (
                  <View style={{ alignItems: 'flex-end', marginTop: -6, marginBottom: 6, paddingRight: 8 }}>
                    <View
                      style={{
                        backgroundColor: 'rgba(127,127,127,0.18)',
                        borderRadius: 999,
                        paddingHorizontal: 8,
                        paddingVertical: 3,
                      }}
                    >
                      <Text style={{ fontSize: 14 }}>👍</Text>
                    </View>
                  </View>
                );
              }
              // 本人でもダンでもない行（通話の記録「📞 ダンと通話」、委譲の依頼、見張りの通知）は吹き出しにせず、
              // 中央寄せの控えめな1行にする（Web版 project-chat-panel と同じ規約）。
              // 通話の記録だけは、かけた側に置く（本人がかけた通話＝右、ダンからの通話＝左）。
              const callBy = callSide(msg);
              if (callBy) {
                const ownerSide = callBy === 'owner';
                const length = callDuration(msg.content || '');
                // LINE の通話履歴と同じ形: 受話器の丸＋「通話時間 3:05」の四角、時刻は外側に。
                return (
                  <View style={[styles.callRow, { flexDirection: ownerSide ? 'row-reverse' : 'row' }]}>
                    <View style={[styles.messageBubble, ownerSide ? styles.myBubble : styles.aiBubble, styles.callCard]}>
                      <View style={styles.callIcon}>
                        <Ionicons name="call" size={18} color="#ffffff" />
                      </View>
                      <Text style={[styles.messageText, ownerSide && styles.myMessageText, styles.callLabel]}>
                        {length ? `通話時間 ${length}` : '通話'}
                      </Text>
                    </View>
                    <Text style={[styles.messageTime, styles.callTime]}>{formatTime(msg.created_at)}</Text>
                  </View>
                );
              }
              // ダンが書いた外部宛ての下書き（送信案）は、行の文字ではなくカードで出す（直して送る・破棄する）
              const card = msg.sender_type === 'ai' ? (msg.content || '').match(SEND_CARD) : null;
              const confirm = msg.sender_type === 'ai' ? (msg.content || '').match(CONFIRM_CARD) : null;
              if (confirm && token) {
                return (
                  <View style={{ marginVertical: 6, maxWidth: '92%', alignSelf: 'flex-start', width: '92%' }}>
                    <ConfirmCard id={confirm[1]} request={(path, init) => apiRequest(path, init ?? {}, token)} onAnswer={(answer) => void handleSend(answer)} />
                  </View>
                );
              }
              if (card && token) {
                return (
                  <View style={{ marginVertical: 6, maxWidth: '92%', alignSelf: 'flex-start', width: '92%' }}>
                    <SendCard onVoiceEdit={openVoiceProposal} id={card[1]} request={(path, init) => apiRequest(path, init ?? {}, token)} />
                  </View>
                );
              }
              if (msg.sender_type === 'system') {
                return (
                  <View style={{ alignItems: 'center', marginVertical: 6, paddingHorizontal: 12 }}>
                    <View style={{ backgroundColor: 'rgba(127,127,127,0.14)', borderRadius: 10, paddingHorizontal: 10, paddingVertical: 5, maxWidth: '90%' }}>
                      <Text style={{ fontSize: 12, lineHeight: 17, color: '#8a8f98' }}>{msg.content}</Text>
                    </View>
                  </View>
                );
              }
              // 並行作業の報告は1行の札（作業の名前と「終わった／止まった」。押すと全文）。本文には流さない（PC と同じ）
              const jobReport = msg.sender_type === 'ai' ? readJobReport(msg.ai_context, msg.content) : null;
              if (jobReport) {
                return (
                  <JobReportCard report={jobReport} messageId={msg.id}
                    renderBody={(body) => <RichMessageContent content={body} mine={false} onOpenUrl={handleOpenMessageUrl} onPlayVideo={openChatMedia} />} />
                );
              }
              const mine = msg.sender_type === 'human';
              // Render the full timeline (text + "N件の作業") when the AI message
              // carries blocks with tool steps or multiple text segments — same
              // rule as the web chat. Otherwise just render the final content.
              const blocks = msg.sender_type === 'ai' ? msg.ai_context?.blocks : undefined;
              const useBlocks =
                !!blocks &&
                blocks.length > 0 &&
                (blocks.some((b) => b.type === 'tool' || b.type === 'error') ||
                  blocks.filter((b) => b.type === 'text' || b.type === 'reasoning').length > 1);
              return (
                <View
                  style={[
                    styles.messageBubble,
                    mine ? styles.myBubble : styles.aiBubble,
                    // 作業ログ入りの吹き出しは幅をコンテンツ任せにしない。
                    // 短いツール行だけの瞬間に吹き出しが異常に細く縮んで
                    // 縦長になるのを防ぐ（プロセスログ表示の幅バグ対策）。
                    (useBlocks || (msg.sender_type === 'ai' && shapeFences(msg.content || '').length > 0)) && !mine && styles.wideBubble,
                    highlightId === msg.id && styles.messageBubbleHighlight,
                  ]}
                >
                  <View style={styles.messageMetaRow}>
                    <Text style={styles.messageSender}>{mine ? ui('You','あなた') : msg.sender_type === 'ai' ? 'Done' : msg.sender_name || 'Done'}</Text>
                    <Text style={styles.messageTime}>{formatTime(msg.created_at)}</Text>
                  </View>
                  <ShapeMessageContext.Provider value={msg.sender_type === 'ai' && !msg.pending ? msg.id : null}>
                  {useBlocks ? (
                    <AiTurnBlocks blocks={blocks!} mine={mine} settled onOpenUrl={handleOpenMessageUrl} onPlayVideo={openChatMedia} />
                  ) : (
                    <RichMessageContent
                      content={msg.content}
                      mine={mine}
                      onOpenUrl={handleOpenMessageUrl}
                      onPlayVideo={openChatMedia}
                      videoProgress={uploadProgress?.id === msg.id ? uploadProgress.value : undefined}
                    />
                  )}
                  </ShapeMessageContext.Provider>
                </View>
              );
            }}
            updateCellsBatchingPeriod={30}
            windowSize={7}
            onScrollToIndexFailed={(info) => {
              // Target not measured yet — scroll near it, then retry once.
              listRef.current?.scrollToOffset({
                offset: info.averageItemLength * info.index,
                animated: false,
              });
              setTimeout(() => {
                try {
                  listRef.current?.scrollToIndex({
                    index: info.index,
                    animated: true,
                    viewPosition: 0.5,
                  });
                } catch {
                  // give up silently
                }
              }, 320);
            }}
          />
          </ShapeRoomContext.Provider>
          </KeepInPlace.Provider>
        )}

        {/* The live in-progress status now lives inside the __live__ bubble
            (server-driven timeline), so no separate activity bar is needed. */}

        {attachmentError && <View accessibilityRole="alert" style={{marginHorizontal:14,marginVertical:8,padding:12,borderRadius:12,backgroundColor:'#fff1eb',flexDirection:'row',gap:9}}><Ionicons name="alert-circle-outline" size={22} color="#a44125"/><Text style={{flex:1,color:'#80351f',fontSize:13}}>{attachmentError}</Text><Pressable accessibilityLabel={ui('Dismiss','閉じる')} onPress={()=>setAttachmentError(null)}><Ionicons name="close" size={22} color="#80351f"/></Pressable></View>}
        {attachments.length > 0 ? (
          <ScrollView
            horizontal
            showsHorizontalScrollIndicator={false}
            style={styles.attachmentBar}
            contentContainerStyle={styles.attachmentBarContent}
          >
            {attachments.map((att) => (
              <AttachmentCard {...att} key={att.key} onRemove={() => removeAttachment(att.key)} />
            ))}
          </ScrollView>
        ) : null}

        {timelineRefs.length > 0 ? (
          <View style={styles.timelineChipsRow}>
            {timelineRefs.map((ref) => (
              <View key={ref.content_id} style={styles.timelineChip}>
                <Ionicons name="film-outline" size={13} color="#245e49" />
                <Text style={styles.timelineChipText} numberOfLines={1}>
                  {ref.title}
                </Text>
                <Pressable
                  hitSlop={8}
                  onPress={() =>
                    setTimelineRefs((current) => current.filter((r) => r.content_id !== ref.content_id))
                  }
                >
                  <Ionicons name="close-circle" size={15} color="#59685f" />
                </Pressable>
              </View>
            ))}
          </View>
        ) : null}

        {/* 入力欄は1段: ［＋］［入力欄］［送信/停止］。制作物の追加は＋のシートの中。 */}
        <View style={[styles.composer, styles.composerRow, { paddingBottom: 6 + insets.bottom }]}>
          <Pressable
            onPress={() => { if (currentProject?.room_id && token) voice.start({roomId:currentProject.room_id,chatTitle:currentProject.title,apiBase:API_BASE_URL,token}); }}
            onLongPress={() => {
              if (!currentProject?.room_id || !token) return;
              const call = {roomId:currentProject.room_id,chatTitle:currentProject.title,apiBase:API_BASE_URL,token};
              Alert.alert(ui("Audio device","音声機器を選ぶ"), ui("Start a voice conversation in this room.","この部屋で会話を始めます。"), [
                {text:ui("Phone / headphones","スマホ・イヤホン"),onPress:()=>voice.start(call)},
                {text:ui("Pin","ピン"),onPress:()=>voice.start({...call,audioEndpoint:'pin'})},
                {text:'Gemini 4 Live',onPress:()=>openGeminiCall(call.roomId)},
              ], {cancelable: true});
            }}
            accessibilityLabel={voice.roomId ? ui("Open call","通話画面を開く") : ui("Start call","通話を始める")} accessibilityRole="button"
            accessibilityHint={ui("Hold to choose an audio device","長押しすると音声機器を選べます")}
            hitSlop={2}
            style={({ pressed }) => [styles.attachButton, styles.composerRowButton, pressed && styles.buttonPressed]}
          >
            <Ionicons name="call-outline" size={22} color="#162e27" />
          </Pressable>
          <Pressable
            onPress={() => setAttachSheetOpen(true)}
            accessibilityRole="button"
            accessibilityLabel={ui("Attach photos, files or a production","写真・ファイル・制作物を添付")}
            hitSlop={6}
            style={({ pressed }) => [styles.attachButton, styles.composerRowButton, pressed && styles.buttonPressed]}
          >
            <Ionicons name="add-circle-outline" size={28} color={timelineRefs.length > 0 ? '#245e49' : '#59685f'} />
          </Pressable>
          <TextInput
            multiline
            onChangeText={setDraft}
            accessibilityLabel={ui("Message Done","ダンへのメッセージ")}
            style={[styles.composerInput, styles.composerInputRow]}
            value={draft}
          />
          {/* Web版と同じ切替: 入力が空でダンが動いている間は停止ボタン。
              文字を打ち始めたら Send に戻る（＝追い連絡）。 */}
          {!draft.trim() && attachments.length === 0 && (streamingHere || liveRunActive) ? (
            <Pressable
              onPress={handleCancelTurn}
              accessibilityRole="button"
              accessibilityLabel={ui("Stop work","ダンの作業を停止")}
              style={({ pressed }) => [styles.stopButton, styles.composerRowSend, pressed && styles.buttonPressed]}
            >
              <Ionicons name="square" size={14} color="#ffffff" />
            </Pressable>
          ) : (
            <Pressable
              disabled={!draft.trim() && attachments.length === 0}
              accessibilityRole="button"
              accessibilityLabel={ui("Send message","メッセージを送信")}
              accessibilityState={{ disabled: !draft.trim() && attachments.length === 0 }}
              onPress={() => handleSend()}
              style={({ pressed }) => [
                styles.sendButton,
                styles.composerRowSend,
                (pressed || (!draft.trim() && attachments.length === 0)) && styles.buttonPressed,
                pressed && pressedScale({ pressed }),
              ]}
            >
              {/* No spinner here — the live "working" indicator already shows in
                  Dan's chat bubble; a second one on the send button is redundant. */}
              <Ionicons name="arrow-up" size={22} color="#fff" />
            </Pressable>
          )}
        </View>
      </KeyboardAvoidingView>



      <Modal
        visible={searchOpen}
        animationType="slide"
        onRequestClose={() => setSearchOpen(false)}
        statusBarTranslucent
      >
        <View style={[styles.searchModalRoot, { paddingTop: insets.top + 8 }]}>
          <View style={styles.searchBar}>
            <Ionicons name="search" size={20} color="#59685f" />
            <TextInput
              autoFocus
              value={searchQuery}
              onChangeText={setSearchQuery}
              onSubmitEditing={() => runSearch(searchQuery)}
              returnKeyType="search"
              placeholder={ui("Search this chat…","チャット内をワード検索…")}
              placeholderTextColor="#59685f"
              style={styles.searchInput}
            />
            {searchLoading ? <ActivityIndicator color="#245e49" size="small" /> : null}
            <Pressable onPress={() => setSearchOpen(false)} hitSlop={8}>
              <Text style={styles.searchCancel}>{ui("Close","閉じる")}</Text>
            </Pressable>
          </View>
          <FlatList
            data={searchResults ?? []}
            keyExtractor={(item) => item.id}
            keyboardShouldPersistTaps="handled"
            contentContainerStyle={styles.searchListContent}
            renderItem={({ item }) => (
              <Pressable
                onPress={() => jumpToMessage(item)}
                style={({ pressed }) => [styles.searchHit, pressed && styles.buttonPressed]}
              >
                <Text style={styles.searchHitMeta}>
                  {(item.sender_type === 'ai' ? "Done" : item.sender_name || 'You') +
                    ' ・ ' +
                    new Date(item.created_at).toLocaleString('ja-JP')}
                </Text>
                {renderSearchSnippet(item.content, searchQuery)}
              </Pressable>
            )}
            ListEmptyComponent={
              searchResults ? (
                <Text style={styles.searchEmpty}>
                  {searchLoading ? ui("Searching…","検索中…") : ui("No matching messages","一致するメッセージはありません")}
                </Text>
              ) : (
                <Text style={styles.searchEmpty}>{ui("Enter a word to search","ワードを入力して検索してください")}</Text>
              )
            }
            ListHeaderComponent={
              searchResults && searchResults.length > 0 ? (
                <Text style={styles.searchCount}>{ui(`${searchResults.length} results · newest first`, `${searchResults.length}件ヒット（新しい順）`)}</Text>
              ) : null
            }
          />
        </View>
      </Modal>

      <Modal
        visible={timelineSheetOpen}
        transparent
        animationType="slide"
        onRequestClose={() => setTimelineSheetOpen(false)}
        statusBarTranslucent
      >
        <View style={styles.sheetRoot}>
          <Pressable style={styles.sheetBackdrop} onPress={() => setTimelineSheetOpen(false)} />
          <View style={[styles.sheet, { paddingBottom: Math.max(insets.bottom, 12) + 12 }]}>
            <View style={styles.sheetGrabber} />
            <Text style={styles.sheetHeading}>{ui("Add a timeline reference","タイムラインを指示の対象にする")}</Text>
            {timelineLoading ? (
              <View style={styles.timelineSheetStatus}>
                <ActivityIndicator color="#245e49" size="small" />
                <Text style={styles.mutedText}>{ui("Loading…","読み込み中…")}</Text>
              </View>
            ) : !timelineChoices || timelineChoices.length === 0 ? (
              <Text style={[styles.mutedText, styles.timelineSheetEmpty]}>
                {ui("No production timelines in this room","この部屋に制作タイムラインはありません")}</Text>
            ) : (
              timelineChoices.map((choice) => {
                const selected = timelineRefs.some((r) => r.content_id === choice.content_id);
                return (
                  <Pressable
                    key={choice.content_id}
                    onPress={() =>
                      setTimelineRefs((current) =>
                        selected
                          ? current.filter((r) => r.content_id !== choice.content_id)
                          : [...current, { content_id: choice.content_id, title: choice.title }],
                      )
                    }
                    style={({ pressed }) => [styles.sheetAction, pressed && styles.sheetActionPressed]}
                  >
                    <Ionicons
                      name={selected ? 'checkbox' : 'square-outline'}
                      size={20}
                      color={selected ? '#245e49' : '#59685f'}
                    />
                    <View style={styles.timelineChoiceMain}>
                      <Text style={styles.sheetActionText} numberOfLines={1}>
                        {choice.title}
                      </Text>
                      {choice.updated_at ? (
                        <Text style={styles.timelineChoiceMeta}>
                          {new Date(choice.updated_at).toLocaleString('ja-JP')}
                        </Text>
                      ) : null}
                    </View>
                  </Pressable>
                );
              })
            )}
            <Pressable
              onPress={() => setTimelineSheetOpen(false)}
              style={({ pressed }) => [styles.sheetCancel, pressed && styles.sheetActionPressed]}
            >
              <Text style={styles.sheetCancelText}>
                {timelineRefs.length > 0 ? ui(`Add ${timelineRefs.length} selected`, `決定（${timelineRefs.length}件選択中）`) : ui("Close","閉じる")}
              </Text>
            </Pressable>
          </View>
        </View>
      </Modal>

      <Modal
        visible={attachSheetOpen}
        transparent
        animationType="slide"
        onRequestClose={() => setAttachSheetOpen(false)}
        statusBarTranslucent
      >
        <View style={styles.sheetRoot}>
          <Pressable style={styles.sheetBackdrop} onPress={() => setAttachSheetOpen(false)} />
          <View style={[styles.sheet, { paddingBottom: Math.max(insets.bottom, 12) + 12 }]}>
            <View style={styles.sheetGrabber} />
            <Text style={styles.sheetHeading}>{ui("Attach","添付する")}</Text>
            <Pressable
              onPress={() => void pickMedia()}
              style={({ pressed }) => [styles.sheetAction, pressed && styles.sheetActionPressed]}
            >
              <Ionicons name="image" size={22} color="#162e27" />
              <Text style={styles.sheetActionText}>{ui("Photos & videos","写真・動画")}</Text>
            </Pressable>
            <View style={styles.sheetDivider} />
            <Pressable
              onPress={() => void pickDocument()}
              style={({ pressed }) => [styles.sheetAction, pressed && styles.sheetActionPressed]}
            >
              <Ionicons name="document" size={22} color="#162e27" />
              <Text style={styles.sheetActionText}>{ui("Files","ファイル")}</Text>
            </Pressable>
            <View style={styles.sheetDivider} />
            <Pressable
              onPress={() => { setAttachSheetOpen(false); void openTimelineSheet(); }}
              style={({ pressed }) => [styles.sheetAction, pressed && styles.sheetActionPressed]}
            >
              <Ionicons name="film" size={22} color="#162e27" />
              <Text style={styles.sheetActionText}>{ui("Production","制作物")}</Text>
            </Pressable>
            <Pressable
              onPress={() => setAttachSheetOpen(false)}
              style={({ pressed }) => [styles.sheetCancel, pressed && styles.sheetActionPressed]}
            >
              <Text style={styles.sheetCancelText}>{ui("Cancel","キャンセル")}</Text>
            </Pressable>
          </View>
        </View>
      </Modal>

      <Modal
        visible={artifactSheetOpen}
        transparent
        animationType="slide"
        onRequestClose={() => setArtifactSheetOpen(false)}
        statusBarTranslucent
      >
        <View style={styles.sheetRoot}>
          <Pressable style={styles.sheetBackdrop} onPress={() => setArtifactSheetOpen(false)} />
          <View style={[styles.sheet, { paddingBottom: Math.max(insets.bottom, 12) + 12 }]}>
            <View style={styles.sheetGrabber} />
            <Text style={styles.sheetHeading}>{ui("Artifacts","成果物")}</Text>
            <ScrollView style={{ maxHeight: 360 }}>
              {artifacts.map((artifact, i) => (
                <Fragment key={artifact.id}>
                  {i > 0 ? <View style={styles.sheetDivider} /> : null}
                  <Pressable
                    onPress={() => { setArtifactSheetOpen(false); handleOpenArtifact(artifact); }}
                    style={({ pressed }) => [styles.sheetAction, pressed && styles.sheetActionPressed]}
                  >
                    <Ionicons name="browsers-outline" size={22} color="#162e27" />
                    <Text style={styles.sheetActionText} numberOfLines={1}>
                      {artifact.label || artifact.slug || 'Artifact'}
                    </Text>
                  </Pressable>
                </Fragment>
              ))}
            </ScrollView>
            <Pressable
              onPress={() => setArtifactSheetOpen(false)}
              style={({ pressed }) => [styles.sheetCancel, pressed && styles.sheetActionPressed]}
            >
              <Text style={styles.sheetCancelText}>{ui("Close","閉じる")}</Text>
            </Pressable>
          </View>
        </View>
      </Modal>

      {/* アプリ内・全画面の動画プレイヤー（expo-video のネイティブプレイヤー）。 */}
      {playingVideo ? (
        <MediaViewer key={playingVideo} items={uniqueMedia([...chatMedia,{url:playingVideo,kind:selectedMediaKind}])} initialUrl={playingVideo} onClose={() => setPlayingVideo(null)} />
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  composerTools:{flexDirection:'row',alignItems:'center',justifyContent:'space-between',gap:6},
  homeHeader:{paddingHorizontal:10,paddingBottom:8},
  hubCard:{padding:24,borderRadius:24,backgroundColor:'#203b31',marginTop:8,marginBottom:24},
  hubEyebrow:{color:'#afc6b8',fontSize:13,fontWeight:'500'},hubTitle:{color:'#f0f5ed',fontSize:36,fontWeight:'600',marginTop:8},
  hubDescription:{color:'#c2d0c6',fontSize:15,lineHeight:23,marginTop:8},hubActions:{flexDirection:'row',gap:12,marginTop:24,alignItems:'center',flexWrap:'wrap'},
  hubSpeak:{flexDirection:'row',alignItems:'center',gap:8,backgroundColor:'#cbe9cd',paddingHorizontal:18,minHeight:48,borderRadius:24},hubSpeakText:{fontSize:16,fontWeight:'600',color:'#102b20'},
  hubChat:{minHeight:48,flexDirection:'row',alignItems:'center',gap:8,paddingHorizontal:4},hubChatText:{color:'#e1ece5',fontSize:15},
  projectSection:{flexDirection:'row',alignItems:'center',justifyContent:'space-between',marginBottom:12},projectSectionTitle:{fontSize:22,color:'#162e27',fontWeight:'600'},
  newProjectAction:{flexDirection:'row',alignItems:'center',gap:4,minHeight:44,paddingHorizontal:12},homeNewProjectText:{color:'#c0cebf',fontSize:15},
  projectSearch:{flexDirection:'row',alignItems:'center',gap:8,backgroundColor:'#232521',borderRadius:14,paddingHorizontal:14,marginBottom:8},projectSearchInput:{flex:1,minHeight:48,color:'#162e27',fontSize:15},

  screen: {
    flex: 1,
    backgroundColor: '#f6f7f3',
  },
  mdBold: {
    fontWeight: '800',
  },
  mdItalic: {
    fontStyle: 'italic',
  },
  mdCode: {
    backgroundColor: 'rgba(244, 240, 232, 0.08)',
    borderRadius: 4,
    color: '#162e27',
    fontFamily: Platform.OS === 'ios' ? 'Menlo' : 'monospace',
    fontSize: 13,
    paddingHorizontal: 4,
  },
  sheetRoot: {
    flex: 1,
    justifyContent: 'flex-end',
  },
  sheetBackdrop: {
    backgroundColor: 'rgba(0, 0, 0, 0.55)',
    bottom: 0,
    left: 0,
    position: 'absolute',
    right: 0,
    top: 0,
  },
  sheet: {
    backgroundColor: '#ffffff',
    borderTopLeftRadius: 24,
    borderTopRightRadius: 24,
    paddingHorizontal: 12,
    paddingTop: 8,
  },
  sheetGrabber: {
    alignSelf: 'center',
    backgroundColor: '#dbe2da',
    borderRadius: 2,
    height: 4,
    marginBottom: 12,
    width: 40,
  },
  sheetHeading: {
    color: '#59685f',
    fontSize: 13,
    fontWeight: '600',
    paddingHorizontal: 8,
    paddingVertical: 8,
    textAlign: 'center',
  },
  sheetAction: {
    alignItems: 'center',
    borderRadius: 12,
    flexDirection: 'row',
    gap: 14,
    paddingHorizontal: 14,
    paddingVertical: 14,
  },
  sheetActionPressed: {
    backgroundColor: 'rgba(244, 240, 232, 0.06)',
  },
  sheetActionText: {
    color: '#162e27',
    fontSize: 16,
    fontWeight: '600',
  },
  sheetActionTextDanger: {
    color: '#ff5a3d',
  },
  sheetDivider: {
    backgroundColor: '#28251f',
    height: 1,
    marginHorizontal: 14,
  },
  sheetConfirmBody: {
    color: '#59685f',
    fontSize: 14,
    lineHeight: 22,
    paddingHorizontal: 18,
    paddingVertical: 16,
    textAlign: 'center',
  },
  sheetPrimaryDanger: {
    alignItems: 'center',
    backgroundColor: '#ff5a3d',
    borderRadius: 12,
    flexDirection: 'row',
    gap: 10,
    justifyContent: 'center',
    marginHorizontal: 4,
    marginTop: 4,
    paddingVertical: 14,
  },
  sheetPrimaryDangerText: {
    color: '#fff',
    fontSize: 16,
    fontWeight: '800',
  },
  sheetCancel: {
    alignItems: 'center',
    borderRadius: 12,
    marginTop: 8,
    paddingVertical: 14,
  },
  sheetCancelText: {
    color: '#59685f',
    fontSize: 15,
    fontWeight: '600',
  },
  appBar: {
    alignItems: 'center',
    backgroundColor: '#f6f7f3',
    borderBottomColor: '#dbe2da',
    borderBottomWidth: 1,
    flexDirection: 'row',
    gap: 4,
    paddingBottom: 12,
    paddingHorizontal: 12,
  },
  appBarIconButton: {
    alignItems: 'center',
    height: 48,
    justifyContent: 'center',
    width: 48,
  },
  appBarRight: {
    alignItems: 'center',
    flexDirection: 'row',
  },
  appBarBackButton: {
    alignItems: 'center',
    flexDirection: 'row',
    gap: 3,
    minHeight: 48,
    minWidth: 48,
    justifyContent: 'center',
    paddingLeft: 2,
    paddingRight: 6,
  },
  // アプリバーのアイコン右上に載せる未読数（👥のコラボ未読）
  iconBadge: {
    position: 'absolute',
    top: 2,
    right: -2,
    minWidth: 18,
    height: 18,
    borderRadius: 9,
    backgroundColor: '#ff5a3d',
    alignItems: 'center',
    justifyContent: 'center',
    paddingHorizontal: 4,
  },
  iconBadgeText: {
    color: '#fffaf5',
    fontSize: 10,
    fontWeight: '900',
  },
  backBadge: {
    alignItems: 'center',
    backgroundColor: '#3f3a33',
    borderRadius: 10,
    height: 20,
    justifyContent: 'center',
    minWidth: 20,
    paddingHorizontal: 6,
  },
  backBadgeText: {
    color: '#162e27',
    fontSize: 11,
    fontWeight: '800',
  },
  appBarTitleBlock: {
    alignItems: 'center',
    flex: 1,
    flexDirection: 'row',
    gap: 10,
    paddingLeft: 8,
  },
  appBarTitleBlockCenter: {
    alignItems: 'center',
    flex: 1,
    justifyContent: 'center',
  },
  appBarTitle: {
    color: '#162e27',
    fontSize: 28,
    fontWeight: '800',
    letterSpacing: -0.5,
  },
  appBarTitleSingle: {
    color: '#162e27',
    fontSize: 17,
    fontWeight: '700',
    letterSpacing: -0.2,
    maxWidth: '85%',
  },
  appBarSubtitle: {
    color: '#59685f',
    fontSize: 11,
    marginTop: 2,
    maxWidth: '85%',
  },
  emptyState: {
    alignItems: 'center',
    flex: 1,
    gap: 14,
    justifyContent: 'center',
    paddingHorizontal: 36,
    paddingTop: 80,
  },
  emptyHint: {
    color: '#59685f',
    fontSize: 14,
    textAlign: 'center',
  },
  chatListItemPressed: {
    backgroundColor: '#1a1815',
  },
  fab: {
    alignItems: 'center',
    backgroundColor: '#162e27',
    borderRadius: 30,
    elevation: 6,
    height: 60,
    justifyContent: 'center',
    position: 'absolute',
    right: 20,
    shadowColor: '#000',
    shadowOffset: { width: 0, height: 4 },
    shadowOpacity: 0.4,
    shadowRadius: 8,
    width: 60,
  },
  fabPressed: {
    opacity: 0.8,
    transform: [{ scale: 0.96 }],
  },
  settingsSectionLabel: {
    color: '#59685f',
    fontSize: 11,
    fontWeight: '700',
    letterSpacing: 1,
    marginBottom: 8,
    marginLeft: 20,
    marginTop: 24,
  },
  settingsCard: {
    backgroundColor: '#ffffff',
    borderColor: '#dbe2da',
    borderRadius: 14,
    borderWidth: 1,
    marginHorizontal: 12,
    overflow: 'hidden',
  },
  settingsRow: {
    alignItems: 'center',
    flexDirection: 'row',
    gap: 12,
    minHeight: 56,
    paddingHorizontal: 16,
    paddingVertical: 12,
  },
  settingsRowDivider: {
    backgroundColor: '#dbe2da',
    height: 1,
    marginLeft: 16,
  },
  settingsRowMain: {
    flex: 1,
  },
  settingsRowLabel: {
    color: '#162e27',
    fontSize: 15,
    fontWeight: '600',
  },
  settingsRowValue: {
    color: '#59685f',
    fontSize: 13,
    marginTop: 2,
  },
  settingsRowHint: {
    paddingHorizontal: 16,
    paddingVertical: 10,
  },
  settingsHintText: {
    color: '#59685f',
    fontSize: 12,
    lineHeight: 17,
  },
  settingsDangerLabel: {
    color: '#ff5a3d',
    flex: 1,
    fontSize: 15,
    fontWeight: '600',
  },
  settingsFootnote: {
    color: '#4a4640',
    fontSize: 11,
    marginTop: 32,
    textAlign: 'center',
  },
  centerScreen: {
    alignItems: 'center',
    backgroundColor: '#f6f7f3',
    flex: 1,
    gap: 14,
    justifyContent: 'center',
  },
  loginWrap: {
    flex: 1,
    justifyContent: 'center',
    padding: 24,
  },
  brandMark: {
    alignItems: 'center',
    alignSelf: 'center',
    backgroundColor: '#162e27',
    borderRadius: 18,
    height: 72,
    justifyContent: 'center',
    marginBottom: 18,
    width: 72,
  },
  brandMarkText: {
    color: '#f6f7f3',
    fontSize: 38,
    fontWeight: '800',
  },
  title: {
    color: '#162e27',
    fontSize: 34,
    fontWeight: '800',
    textAlign: 'center',
  },
  subtitle: {
    color: '#59685f',
    fontSize: 14,
    marginBottom: 34,
    marginTop: 6,
    textAlign: 'center',
  },
  form: {
    gap: 12,
  },
  input: {
    backgroundColor: '#ffffff',
    borderColor: '#dbe2da',
    borderRadius: 14,
    borderWidth: 1,
    color: '#162e27',
    fontSize: 16,
    minHeight: 54,
    paddingHorizontal: 16,
  },
  primaryButton: {
    alignItems: 'center',
    backgroundColor: '#162e27',
    borderRadius: 14,
    height: 54,
    justifyContent: 'center',
    marginTop: 6,
  },
  primaryButtonText: {
    color: '#f6f7f3',
    fontSize: 16,
    fontWeight: '800',
  },
  buttonPressed: {
    opacity: 0.55,
  },
  listHeader: {
    alignItems: 'center',
    borderBottomColor: '#dbe2da',
    borderBottomWidth: 1,
    flexDirection: 'row',
    gap: 12,
    minHeight: 68,
    paddingHorizontal: 16,
    paddingVertical: 10,
  },
  listTitle: {
    color: '#162e27',
    fontSize: 26,
    fontWeight: '800',
  },
  projectListContent: {
    paddingHorizontal: 10,
    paddingVertical: 8,
  },
  chatListItem: {
    alignItems: 'center',
    borderBottomColor: '#dbe2da',
    borderBottomWidth: 1,
    flexDirection: 'row',
    gap: 12,
    minHeight: 76,
    paddingHorizontal: 6,
    paddingVertical: 10,
  },
  chatAvatar: {
    alignItems: 'center',
    backgroundColor: '#162e27',
    borderRadius: 24,
    height: 48,
    justifyContent: 'center',
    width: 48,
  },
  chatAvatarText: {
    color: '#f6f7f3',
    fontSize: 20,
    fontWeight: '800',
  },
  chatListBody: {
    flex: 1,
    minWidth: 0,
  },
  runningDotWrap: {
    alignItems: 'center',
    height: 12,
    justifyContent: 'center',
    position: 'absolute',
    right: 0,
    top: 0,
    width: 12,
  },
  runningDotRing: {
    backgroundColor: '#34d399',
    borderRadius: 6,
    height: 12,
    position: 'absolute',
    width: 12,
  },
  runningDotCore: {
    backgroundColor: '#10b981',
    borderRadius: 4.5,
    height: 9,
    width: 9,
  },
  chatListPreviewRunning: {
    color: '#34d399',
    fontWeight: '600',
  },
  chatListTopRow: {
    alignItems: 'center',
    flexDirection: 'row',
    gap: 8,
  },
  chatListTitleRow: {
    alignItems: 'center',
    flex: 1,
    flexDirection: 'row',
    gap: 4,
  },
  chatListPinIcon: {
    transform: [{ rotate: '45deg' }],
  },
  chatListTitle: {
    color: '#162e27',
    flex: 1,
    fontSize: 16,
    fontWeight: '800',
  },
  chatListTime: {
    color: '#59685f',
    fontSize: 11,
  },
  chatListPreview: {
    color: '#59685f',
    fontSize: 13,
    lineHeight: 18,
    marginTop: 4,
  },
  listFooter: {
    borderTopColor: '#dbe2da',
    borderTopWidth: 1,
    gap: 8,
    padding: 12,
  },
  secondaryFooterButton: {
    alignItems: 'center',
    backgroundColor: '#ffffff',
    borderColor: '#dbe2da',
    borderRadius: 12,
    borderWidth: 1,
    minHeight: 42,
    justifyContent: 'center',
    paddingHorizontal: 12,
  },
  secondaryFooterButtonText: {
    color: '#304d40',
    fontSize: 13,
    fontWeight: '700',
  },
  chatWrap: {
    flex: 1,
  },
  header: {
    alignItems: 'center',
    borderBottomColor: '#dbe2da',
    borderBottomWidth: 1,
    flexDirection: 'row',
    gap: 10,
    minHeight: 64,
    paddingHorizontal: 12,
    paddingVertical: 9,
  },
  headerCenter: {
    flex: 1,
    minWidth: 0,
  },
  headerTitle: {
    color: '#162e27',
    fontSize: 17,
    fontWeight: '800',
  },
  headerMeta: {
    color: '#908a83',
    fontSize: 11,
    marginTop: 2,
  },
  iconButton: {
    alignItems: 'center',
    backgroundColor: '#ffffff',
    borderColor: '#dbe2da',
    borderRadius: 12,
    borderWidth: 1,
    height: 42,
    justifyContent: 'center',
    minWidth: 42,
    paddingHorizontal: 8,
  },
  iconButtonText: {
    color: '#162e27',
    fontSize: 14,
    fontWeight: '800',
  },
  headerUnreadBadge: {
    alignItems: 'center',
    backgroundColor: '#ff5a3d',
    borderRadius: 14,
    minWidth: 28,
    height: 28,
    justifyContent: 'center',
    paddingHorizontal: 8,
  },
  headerUnreadText: {
    color: '#fffaf5',
    fontSize: 12,
    fontWeight: '900',
  },
  unreadBadge: {
    alignItems: 'center',
    backgroundColor: '#ff5a3d',
    borderRadius: 13,
    minWidth: 26,
    height: 26,
    justifyContent: 'center',
    paddingHorizontal: 7,
  },
  unreadBadgeText: {
    color: '#fffaf5',
    fontSize: 11,
    fontWeight: '900',
  },
  artifactTabs: {
    alignItems: 'center',
    borderBottomColor: '#dbe2da',
    borderBottomWidth: 1,
    flexDirection: 'row',
    gap: 8,
    minHeight: 48,
    paddingHorizontal: 12,
    paddingVertical: 7,
  },
  artifactTab: {
    backgroundColor: '#f5eedc',
    borderColor: '#d8c9a1',
    borderRadius: 12,
    borderWidth: 1,
    maxWidth: 220,
    minHeight: 34,
    justifyContent: 'center',
    paddingHorizontal: 12,
  },
  artifactTabText: {
    color: '#162e27',
    fontSize: 13,
    fontWeight: '800',
  },
  webView: {
    backgroundColor: '#f6f7f3',
    flex: 1,
  },
  webViewLoading: {
    ...StyleSheet.absoluteFillObject,
    alignItems: 'center',
    backgroundColor: '#f6f7f3',
    justifyContent: 'center',
  },
  centerPanel: {
    alignItems: 'center',
    flex: 1,
    gap: 10,
    justifyContent: 'center',
    paddingHorizontal: 24,
  },
  messagesRefreshBar: {
    alignItems: 'center',
    backgroundColor: '#ffffff',
    borderBottomColor: '#dbe2da',
    borderBottomWidth: 1,
    flexDirection: 'row',
    gap: 8,
    justifyContent: 'center',
    paddingVertical: 4,
  },
  messagesRefreshText: {
    color: '#59685f',
    fontSize: 12,
  },
  emptyTitle: {
    color: '#162e27',
    fontSize: 22,
    fontWeight: '800',
  },
  mutedText: {
    color: '#59685f',
    fontSize: 14,
  },
  messageList: {
    gap: 10,
    padding: 14,
    paddingBottom: 18,
  },
  messageBubble: {
    borderRadius: 16,
    maxWidth: '88%',
    overflow: 'hidden',
    paddingHorizontal: 14,
    paddingVertical: 10,
  },
  myBubble: {alignSelf:'flex-end',backgroundColor:'#e2eddf',borderColor:'#dbe2da',borderWidth:1},
  aiBubble: {alignSelf:'flex-start',backgroundColor:'#ffffff',borderColor:'#dbe2da',borderWidth:1},
  mutedSegment: {
    opacity: 0.55,
  },
  // 作業ログ（ツール実行の流れ）を含む吹き出し用。幅を安定させ、短いログ行
  // だけの瞬間に吹き出しが細く縮む「不自然な縦長レイアウト」を防ぐ。
  wideBubble: {
    width: '88%',
  },
  toolGroup: {
    marginVertical: 6,
  },
  toolGroupHeader: {
    alignItems: 'center',
    flexDirection: 'row',
    gap: 5,
  },
  kindChips: { flexDirection: 'row', gap: 4, flexShrink: 1 },
  kindChip: { flexDirection: 'row', alignItems: 'center', gap: 2, backgroundColor: '#eef4f0', borderRadius: 999, paddingHorizontal: 6, paddingVertical: 1 },
  kindChipText: { color: '#3d5a4c', fontSize: 11, fontVariant: ['tabular-nums'] },
  toolGroupTime: { color: '#7a8f86', fontSize: 11.5, marginLeft: 'auto', fontVariant: ['tabular-nums'] },
  toolGroupNow: { marginTop: 4, marginLeft: 18, marginRight: 4 },
  toolRowThink: { color: '#7a8f86', fontStyle: 'italic' },
  toolGroupLabel: {
    color: '#59685f',
    fontSize: 12.5,
  },
  toolGroupBody: {
    borderLeftColor: '#dbe2da',
    borderLeftWidth: 2,
    gap: 6,
    marginLeft: 6,
    marginTop: 6,
    paddingLeft: 10,
  },
  toolRow: {
    flexDirection: 'row',
    gap: 6,
  },
  toolRowIcon: {
    marginTop: 2,
  },
  toolRowMain: {
    flex: 1,
    // RN flex items default to minWidth:auto, so a long command/path (one
    // unbreakable "word") refuses to shrink and overflows the bubble. minWidth:0
    // lets it shrink and the Text wrap/break instead.
    minWidth: 0,
  },
  toolRowText: {
    color: '#2f3d36',
    flexShrink: 1,
    fontSize: 12.5,
    lineHeight: 18,
  },
  typingBubble: { paddingVertical: 10, paddingHorizontal: 14, alignSelf: 'flex-start', flexDirection: 'row', alignItems: 'center', maxWidth: '88%' },
  typingLabel: { marginLeft: 10, fontSize: 13, color: '#7a8f86', flexShrink: 1 },
  typingInline: { flexDirection: 'row', alignItems: 'center', marginTop: 6 },
  liveStatusRow: {
    alignItems: 'center',
    flexDirection: 'row',
    gap: 8,
    marginTop: 6,
  },
  liveStatusText: {
    color: '#245e49',
    flexShrink: 1,
    fontSize: 12.5,
    lineHeight: 18,
  },
  messageBubbleHighlight: {
    borderColor: '#245e49',
    borderWidth: 2,
  },
  // ダンがまだ読み込んでいない追い連絡（仮送信）。読み込まれると通常表示に戻る。
  pendingFollowupBubble: {
    opacity: 0.55,
  },
  pendingFollowupLabel: {
    color: '#59685f',
    fontSize: 11,
    marginTop: 4,
    textAlign: 'right',
  },
  searchModalRoot: {
    backgroundColor: '#f6f7f3',
    flex: 1,
  },
  searchBar: {
    alignItems: 'center',
    borderBottomColor: '#dbe2da',
    borderBottomWidth: 1,
    flexDirection: 'row',
    gap: 8,
    paddingBottom: 10,
    paddingHorizontal: 14,
  },
  searchInput: {
    color: '#162e27',
    flex: 1,
    fontSize: 15,
    paddingVertical: 4,
  },
  searchCancel: {
    color: '#245e49',
    fontSize: 14,
    fontWeight: '600',
  },
  searchListContent: {
    paddingBottom: 40,
  },
  searchCount: {
    color: '#59685f',
    fontSize: 12,
    paddingHorizontal: 16,
    paddingTop: 10,
    paddingBottom: 4,
  },
  searchHit: {
    borderBottomColor: '#dbe2da',
    borderBottomWidth: 1,
    paddingHorizontal: 16,
    paddingVertical: 11,
  },
  searchHitMeta: {
    color: '#59685f',
    fontSize: 11.5,
    marginBottom: 3,
  },
  searchHitText: {
    color: '#c8c2b8',
    fontSize: 13.5,
    lineHeight: 19,
  },
  searchHitMark: {
    backgroundColor: '#caa83a',
    color: '#111',
  },
  searchEmpty: {
    color: '#59685f',
    fontSize: 14,
    paddingHorizontal: 16,
    paddingVertical: 28,
    textAlign: 'center',
  },
  toolRowErr: {
    color: '#ff8a73',
  },
  toolRowDetail: {
    color: '#59685f',
    fontSize: 11.5,
    lineHeight: 16,
    marginTop: 2,
  },
  messageMetaRow: {
    alignItems: 'center',
    flexDirection: 'row',
    gap: 8,
    marginBottom: 5,
  },
  messageSender: {
    color: '#59685f',
    fontSize: 11,
    fontWeight: '800',
  },
  messageTime: {
    color: '#59685f',
    fontSize: 11,
  },
  messageText: {
    color: '#162e27',
    fontSize: 15,
    lineHeight: 22,
  },
  callRow: { alignItems: 'flex-end', gap: 6 },
  callCard: { flexDirection: 'row', alignItems: 'center', gap: 10, paddingVertical: 10, paddingRight: 18, maxWidth: undefined, alignSelf: 'auto' },
  callIcon: { width: 34, height: 34, borderRadius: 17, backgroundColor: '#245e49', alignItems: 'center', justifyContent: 'center' },
  callLabel: { fontWeight: '700' },
  callTime: { marginBottom: 2 },
  messageContentWrap: {
    gap: 8,
  },
  messageLink: {
    color: '#245e49',
    fontWeight: '800',
    textDecorationLine: 'underline',
  },
  myMessageText: {
    color: '#162e27',
  },
  myMessageLink: {
    color: '#0b4aa0',
  },
  messageImage: {
    backgroundColor: '#f6f7f3',
    borderColor: '#dbe2da',
    borderRadius: 12,
    borderWidth: 1,
    height: 220,
    maxWidth: '100%',
    width: 260,
  },
  videoThumbWrap: {
    alignItems: 'center',
    backgroundColor: '#000',
    justifyContent: 'center',
    overflow: 'hidden',
  },
  messageVideoThumb: {
    borderColor: '#dbe2da',
    borderRadius: 12,
    borderWidth: 1,
    height: 220,
    maxWidth: '100%',
    width: 260,
  },
  videoPlayBadge: {
    alignItems: 'center',
    backgroundColor: 'rgba(244,240,232,0.92)',
    borderRadius: 999,
    height: 30,
    justifyContent: 'center',
    width: 30,
  },
  videoPlayBadgeSmall: {
    alignItems: 'center',
    backgroundColor: 'rgba(18,17,15,0.45)',
    borderRadius: 999,
    height: 20,
    justifyContent: 'center',
    width: 20,
  },
  videoPlayerBackdrop: {
    backgroundColor: '#000',
    flex: 1,
  },
  videoPlayerView: {
    backgroundColor: '#000',
    flex: 1,
    width: '100%',
  },
  videoCenterOverlay: {
    alignItems: 'center',
    justifyContent: 'center',
  },
  videoPlayerClose: {
    alignItems: 'center',
    backgroundColor: 'rgba(0,0,0,0.55)',
    borderRadius: 999,
    height: 40,
    justifyContent: 'center',
    position: 'absolute',
    right: 16,
    top: 44,
    width: 40,
  },
  mediaCard: {
    backgroundColor: '#ffffff',
    borderColor: '#dbe2da',
    borderRadius: 12,
    borderWidth: 1,
    gap: 3,
    padding: 10,
  },
  mediaCardRow: {
    alignItems: 'center',
    flexDirection: 'row',
    gap: 8,
  },
  myMediaCard: {
    backgroundColor: '#ebe4d8',
    borderColor: '#d2c8b8',
  },
  mediaCardTitle: {
    color: '#162e27',
    fontSize: 13,
    fontWeight: '800',
  },
  mediaCardUrl: {
    color: '#59685f',
    fontSize: 12,
    lineHeight: 17,
  },
  myMediaCardUrl: {
    color: '#4d463e',
  },
  activityBar: {
    alignItems: 'center',
    borderTopColor: '#dbe2da',
    borderTopWidth: 1,
    flexDirection: 'row',
    gap: 8,
    paddingHorizontal: 14,
    paddingVertical: 8,
  },
  activityText: {
    color: '#304d40',
    flex: 1,
    fontSize: 12,
  },
  composer: {paddingHorizontal:16,paddingTop:10,borderTopWidth:1,borderTopColor:'#dbe2da',backgroundColor:'#f6f7f3',gap:5},
  // チャットの入力は1段（＋・入力欄・送信を横に並べる）。チャットの表示域を広く取るため上下の余白も詰める。
  composerRow: {flexDirection:'row',alignItems:'flex-end',paddingHorizontal:6,paddingTop:6,gap:4},
  composerInputRow: {flex:1,minHeight:44,borderRadius:22,paddingVertical:10,paddingHorizontal:14},
  composerRowButton: {height:44,width:40},
  composerRowSend: {width:44,height:44,borderRadius:22,marginLeft:0},
  // チャット画面のアプリバー: 上下の余白を詰め、印を4つ並べても題名が残るよう幅を40に。
  chatAppBar: {paddingBottom:0,paddingHorizontal:4,gap:0},
  chatAppBarIcon: {width:40},
  chatBarCount: {position:'absolute',top:8,right:2,minWidth:16,height:16,borderRadius:8,paddingHorizontal:3,backgroundColor:'#e4e9e3',borderWidth:1.5,borderColor:'#f6f7f3',alignItems:'center',justifyContent:'center'},
  chatBarCountText: {color:'#304d40',fontSize:10,fontWeight:'800'},
  chatBarDot: {position:'absolute',top:9,right:6,width:8,height:8,borderRadius:4,backgroundColor:'#d9534f',borderWidth:1.5,borderColor:'#f6f7f3'},
  attachButton: {
    alignItems: 'center',
    height: 48,
    justifyContent: 'center',
    width: 48,
  },
  attachmentBar: {
    borderTopColor: '#dbe2da',
    borderTopWidth: 1,
    maxHeight: 156,
  },
  attachmentBarContent: {
    gap: 8,
    padding: 10,
  },
  attachmentChip: {
    alignItems: 'center',
    backgroundColor: '#ffffff',
    borderColor: '#dbe2da',
    borderRadius: 12,
    borderWidth: 1,
    flexDirection: 'row',
    gap: 8,
    maxWidth: 200,
    paddingLeft: 6,
    paddingRight: 26,
    paddingVertical: 6,
  },
  attachmentThumb: {
    backgroundColor: '#ffffff',
    borderRadius: 8,
    height: 56,
    width: 56,
  },
  attachmentThumbIcon: {
    alignItems: 'center',
    justifyContent: 'center',
  },
  attachmentName: {
    color: '#304d40',
    flexShrink: 1,
    fontSize: 12,
  },
  attachmentRemove: {
    alignItems: 'center',
    backgroundColor: '#304d40',
    borderRadius: 9,
    height: 18,
    justifyContent: 'center',
    position: 'absolute',
    right: 4,
    top: 4,
    width: 18,
  },
  composerInput: {minHeight:52,maxHeight:150,borderRadius:16,borderWidth:1,borderColor:'#dbe2da',backgroundColor:'#fff',color:'#162e27',fontSize:16,lineHeight:23,paddingHorizontal:16,paddingVertical:12,textAlignVertical:'top'},
  sendButton: {width:48,height:48,borderRadius:24,backgroundColor:'#245e49',alignItems:'center',justifyContent:'center',marginLeft:'auto'},
  sendButtonText: {
    color: '#f6f7f3',
    fontSize: 14,
    fontWeight: '800',
  },
  // 停止ボタン（実行中・入力欄が空のときだけ Send と入れ替わる）
  stopButton: {width:48,height:48,borderRadius:24,backgroundColor:'#245e49',alignItems:'center',justifyContent:'center',marginLeft:'auto'},
  stopButtonText: {
    color: '#ffffff',
    fontSize: 14,
    fontWeight: '800',
  },
  // タイムライン参照の選択チップ（入力欄の上）
  timelineChipsRow: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 6,
    paddingHorizontal: 12,
    paddingTop: 6,
  },
  timelineChip: {
    alignItems: 'center',
    backgroundColor: '#e2eddf',
    borderColor: '#dbe2da',
    borderRadius: 14,
    borderWidth: 1,
    flexDirection: 'row',
    gap: 5,
    maxWidth: '80%',
    paddingHorizontal: 9,
    paddingVertical: 5,
  },
  timelineChipText: {
    color: '#245e49',
    flexShrink: 1,
    fontSize: 12.5,
  },
  timelineSheetStatus: {
    alignItems: 'center',
    flexDirection: 'row',
    gap: 8,
    paddingVertical: 14,
  },
  timelineSheetEmpty: {
    paddingVertical: 14,
  },
  timelineChoiceMain: {
    flex: 1,
    minWidth: 0,
  },
  timelineChoiceMeta: {
    color: '#59685f',
    fontSize: 11.5,
    marginTop: 1,
  },
  drawerBackdrop: {
    ...StyleSheet.absoluteFillObject,
    flexDirection: 'row',
    zIndex: 20,
  },
  drawerShade: {
    ...StyleSheet.absoluteFillObject,
    backgroundColor: 'rgba(0,0,0,0.45)',
  },
  drawer: {
    backgroundColor: '#ffffff',
    borderRightColor: '#dbe2da',
    borderRightWidth: 1,
    height: '100%',
    padding: 14,
    width: 318,
  },
  drawerHeader: {
    alignItems: 'center',
    flexDirection: 'row',
    justifyContent: 'space-between',
    marginBottom: 12,
  },
  drawerTitle: {
    color: '#162e27',
    fontSize: 20,
    fontWeight: '800',
  },
  closeButton: {
    alignItems: 'center',
    height: 36,
    justifyContent: 'center',
    width: 36,
  },
  closeButtonText: {
    color: '#162e27',
    fontSize: 28,
  },
  newProjectButton: {
    alignItems: 'center',
    backgroundColor: '#162e27',
    borderRadius: 12,
    height: 44,
    justifyContent: 'center',
    marginBottom: 12,
  },
  newProjectText: {
    color: '#f6f7f3',
    fontSize: 14,
    fontWeight: '800',
  },
  projectList: {
    flex: 1,
  },
  projectItem: {
    backgroundColor: '#ffffff',
    borderColor: '#dbe2da',
    borderRadius: 12,
    borderWidth: 1,
    marginBottom: 8,
    padding: 12,
    position: 'relative',
  },
  projectItemActive: {
    borderColor: '#162e27',
  },
  projectTitle: {
    color: '#162e27',
    fontSize: 14,
    fontWeight: '800',
  },
  projectMeta: {
    color: '#59685f',
    fontSize: 12,
    lineHeight: 17,
    marginTop: 5,
  },
  projectTime: {
    color: '#59685f',
    fontSize: 11,
    marginTop: 7,
  },
  drawerUnreadBadge: {
    alignItems: 'center',
    backgroundColor: '#ff5a3d',
    borderRadius: 12,
    minWidth: 24,
    height: 24,
    justifyContent: 'center',
    paddingHorizontal: 7,
    position: 'absolute',
    right: 10,
    top: 10,
  },
  drawerFooter: {
    borderTopColor: '#dbe2da',
    borderTopWidth: 1,
    gap: 8,
    paddingTop: 12,
  },
  drawerAction: {
    backgroundColor: '#ffffff',
    borderColor: '#dbe2da',
    borderRadius: 12,
    borderWidth: 1,
    padding: 12,
  },
  drawerActionText: {
    color: '#304d40',
    fontSize: 13,
    fontWeight: '700',
  },
});
