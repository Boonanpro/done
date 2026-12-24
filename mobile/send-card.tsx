// 送信案カード（部屋のチャットの `[送信案: <id>]` 行）。ダンが書いた外部宛ての下書きを、ここで直して送る／破棄する。
// これまでアプリの部屋のチャットでは描かれず、行の文字がそのまま出ていた（Web とコラボ窓口にはあった）。
// 待ちの間は丸い読み込み表示を出さず、ボタンの文字で状態を見せる（LINE と同じ方針）。
import { useEffect, useRef, useState } from 'react';
import { Image, Linking, Pressable, StyleSheet, Text, TextInput, View } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { CopyBodyButton } from './copy-body-button';
import { DraftBodyEditor } from './draft-body-editor';

type Proposal = {
  id: string;
  status: string;
  content?: string | null;
  action_data?: {
    channel?: string; to?: string; to_name?: string | null; subject?: string | null; intent?: string | null;
    attachments?: { name: string; url: string }[] | null; sent_at?: string | null;
  } | null;
};
type Request = <T>(path: string, init?: RequestInit) => Promise<T>;

const CHANNEL: Record<string, string> = {
  email: 'メール', instagram_dm: 'Instagram DM', instagram_comment: 'Instagram コメント', line: 'LINE', sms: 'SMS',
  web_form: 'Webフォーム', chatwork: 'Chatwork', slack: 'Slack', x_dm: 'X DM', collab: '外部窓口', other: 'メッセージ',
};
export const SEND_CARD = /^\s*\[送信案: ([0-9a-fA-F-]{8,})\]\s*$/;
export const CONFIRM_CARD = /^\s*\[確認: ([0-9a-fA-F-]{8,})\]\s*$/;

/** 確認カード: 取り返しのつかない確定の前に、何がどうなるかを並べてボタン1つで答える（答えは本人の発言として部屋に届く）。 */
export function ConfirmCard({ id, request, onAnswer }: { id: string; request: Request; onAnswer: (text: string) => void }) {
  const [p, setP] = useState<(Proposal & { title?: string }) | null>(null);
  const [choice, setChoice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    request<Proposal & { title?: string }>(`/chat/proposals/${id}`).then(setP).catch(() => setError('確認カードを読み込めませんでした'));
  }, [id]);   // eslint-disable-line react-hooks/exhaustive-deps
  if (!p) return error ? <Text style={st.muted}>{error}</Text> : <View style={[st.card, { height: 120 }]} />;
  const ad = (p.action_data || {}) as { items?: { label: string; value: string }[]; products?: { name: string; url: string; image_url: string; store_logo_url?: string }[]; choices?: string[]; confirm_label?: string };
  const choices = ad.choices || [];
  const pending = p.status === 'pending';
  const answer = async (approve: boolean) => {
    if (approve && choices.length > 0 && !choice) { setError('どれにするか選んでください'); return; }
    setBusy(true); setError('');
    try {
      const next = await request<Proposal>(`/chat/proposals/${id}/respond`, { method: 'POST', body: JSON.stringify({ action: approve ? 'approve' : 'reject' }) });
      setP({ ...p, status: next.status });
      onAnswer(approve ? `承認: ${p.title}${choice ? `（${choice}）` : ''}` : `やめる: ${p.title}`);
    } catch {
      setError('答えを送れませんでした。もう一度押すか、チャットで伝えてください');
    } finally {
      setBusy(false);
    }
  };
  return (
    <View style={[st.card, !pending && st.cardDone]}>
      <View style={st.head}>
        <Ionicons name={pending ? 'shield-checkmark-outline' : p.status === 'approved' ? 'checkmark-circle-outline' : 'close-circle-outline'} size={15} color="#245e49" />
        <Text style={st.title} numberOfLines={2}>{p.title}</Text>
        {!pending ? <Text style={st.state}>{p.status === 'approved' ? '承認しました' : 'やめました'}</Text> : null}
      </View>
      <View style={st.rows}>
        {(ad.items || []).map((it, i) => (
          <View key={i} style={st.row}>
            <Text style={st.rowLabel}>{it.label}</Text>
            <Text style={st.rowValue} selectable>{it.value}</Text>
          </View>
        ))}
      </View>
      {ad.products?.length ? (
        <View style={st.productList}>
          {ad.products.filter(product => product.url.startsWith('https://')).map((product, i) => (
            <Pressable key={i} accessibilityRole="link" accessibilityLabel={product.name + 'の商品ページ'} style={st.product}
              onPress={() => Linking.openURL(product.url).catch(() => setError('商品ページを開けませんでした'))}>
              <Image source={{ uri: product.image_url }} resizeMode="contain" style={st.productImage} />
              <Text style={st.productName}>{product.name}</Text>
              {product.store_logo_url ? <Image source={{ uri: product.store_logo_url }} resizeMode="contain" style={st.storeLogo} /> : null}
            </Pressable>
          ))}
        </View>
      ) : null}
      {choices.length > 0 ? (
        <View style={{ gap: 6 }}>
          {choices.map((c) => (
            <Pressable key={c} disabled={!pending || busy} onPress={() => setChoice(c)} style={[st.choice, choice === c && st.choiceOn]}>
              <Ionicons name={choice === c ? 'radio-button-on' : 'radio-button-off'} size={15} color="#245e49" />
              <Text style={st.choiceText}>{c}</Text>
            </Pressable>
          ))}
        </View>
      ) : null}
      {error ? <Text style={st.error}>{error}</Text> : null}
      {pending ? (
        <View style={st.buttons}>
          <Pressable style={({ pressed }) => [st.btn, st.ghost, pressed && st.pressed]} disabled={busy} onPress={() => answer(false)}>
            <Text style={st.ghostText}>やめる</Text>
          </Pressable>
          <Pressable style={({ pressed }) => [st.btn, st.primary, (pressed || busy) && st.pressed]} disabled={busy} onPress={() => answer(true)}>
            <Text style={st.primaryText}>{busy ? '送っています…' : ad.confirm_label || '承認する'}</Text>
          </Pressable>
        </View>
      ) : null}
    </View>
  );
}

export function SendCard({ id, request, onVoiceEdit }: { id: string; request: Request; onVoiceEdit?: (id: string) => Promise<void> }) {
  const [p, setP] = useState<Proposal | null>(null);
  const [failed, setFailed] = useState(false);
  const [body, setBody] = useState('');
  const [dirty, setDirty] = useState(false);
  const dirtyRef = useRef(false);
  const [busy, setBusy] = useState<'send' | 'discard' | 'voice' | null>(null);
  const [error, setError] = useState('');
  const loaded = useRef('');
  const status = useRef('');
  const requestRef = useRef(request);
  requestRef.current = request;
  const actionInFlight = useRef(false);
  const loadVersion = useRef(0);
  const mounted = useRef(true);
  const focused = useRef(false);
  const activeId = useRef(id);
  activeId.current = id;
  // 打った文はその場で保存する。送信を押すまで端末の中にしか無いと、画面が切り替わった時に消える。
  const bodyRef = useRef('');
  const base = useRef('');   // 今の本文の元になった保存済みの本文
  const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const saving = useRef<Promise<void> | null>(null);
  const [saveState, setSaveState] = useState('');

  const stopTimer = () => { if (saveTimer.current) clearTimeout(saveTimer.current); saveTimer.current = null; };
  const save = async () => {
    stopTimer();
    while (saving.current) await saving.current;
    const text = bodyRef.current;
    if (actionInFlight.current || activeId.current !== id || !dirtyRef.current || status.current !== 'pending' || !text.trim()) return;
    const run = async () => {
      if (mounted.current) setSaveState('保存しています…');
      try {
        // ダンや別の端末が先に直していたら、サーバーが断る（黙って上書きしない）。手元の文は残る。
        await requestRef.current(`/chat/proposals/${id}/draft`, { method: 'PATCH', body: JSON.stringify({ body: text, expected_body: base.current }) });
        if (activeId.current !== id) return;
        ++loadVersion.current;
        base.current = text; loaded.current = text;
        dirtyRef.current = bodyRef.current !== text;
        if (mounted.current) { setDirty(dirtyRef.current); setError(''); setSaveState(dirtyRef.current ? '' : '保存しました'); }
      } catch {
        if (mounted.current && activeId.current === id) { setSaveState(''); setError('直した文をまだ保存できていません。文はこの画面に残っています'); }
      }
    };
    saving.current = run();
    await saving.current;
    saving.current = null;
  };

  const load = async () => {
    if (actionInFlight.current) return;
    const version = ++loadVersion.current;
    try {
      const got = await requestRef.current<Proposal>(`/chat/proposals/${id}`);
      if (!mounted.current || version !== loadVersion.current) return;
      setP(got); status.current = got.status;
      if ((!dirtyRef.current && !focused.current) || got.status !== 'pending') {
        setBody(got.content || ''); bodyRef.current = got.content || ''; base.current = got.content || '';
      }
      loaded.current = got.content || '';
      setFailed(false);
    } catch {
      if (mounted.current && version === loadVersion.current) setFailed(true);
    }
  };
  useEffect(() => {
    mounted.current = true;
    setP(null); setBody(''); setDirty(false); dirtyRef.current = false;
    focused.current = false; actionInFlight.current = false; setBusy(null);
    loaded.current = ''; status.current = ''; setFailed(false); setError('');
    bodyRef.current = ''; base.current = ''; setSaveState('');
    void load();
    // 送信中（ダンが手で送っている）や更新を拾う。届いた後は止める。
    const timer = setInterval(() => { if (!status.current || ['pending', 'sending'].includes(status.current)) void load(); if (dirtyRef.current && !saveTimer.current && !saving.current) void save(); }, 15000);
    return () => {
      stopTimer();
      // 画面が閉じる時に、まだ届いていない文を出しておく
      if (dirtyRef.current && status.current === 'pending' && !actionInFlight.current && bodyRef.current.trim()) {
        const text = bodyRef.current;
        const send = () => requestRef.current(`/chat/proposals/${id}/draft`, { method: 'PATCH', body: JSON.stringify({ body: text, expected_body: base.current }) }).catch(() => undefined);
        if (saving.current) void saving.current.then(send); else void send();
      }
      mounted.current = false; ++loadVersion.current; clearInterval(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  if (failed && !p) return <Text style={st.muted}>送信案を読み込めませんでした</Text>;
  if (!p) return <View style={[st.card, { height: 120 }]} />;

  const ad = p.action_data || {};
  const channel = CHANNEL[ad.channel || 'other'] || ad.channel || 'メッセージ';
  const pending = p.status === 'pending';
  // 取り下げた案は画面から消す。送った案は印（チェック）と淡い色だけで見せ、文字の札は付けない（2026-10-03）
  if (p.status === 'rejected') return null;
  const state = p.status === 'sending' ? '送信中' : saveState;

  const act = async (kind: 'send' | 'discard' | 'voice') => {
    if (actionInFlight.current) return;
    actionInFlight.current = true;
    ++loadVersion.current;
    stopTimer();
    setBusy(kind); setError(''); setSaveState('');
    try {
      if (saving.current) await saving.current;
      if (kind !== 'discard' && (dirty || body !== loaded.current)) {
        await request(`/chat/proposals/${id}/draft`, { method: 'PATCH', body: JSON.stringify({ body }) });
      }
      if (kind === 'voice') {
        if (mounted.current && activeId.current === id) await onVoiceEdit?.(id);
        return;
      }
      const next = await request<Proposal>(`/chat/proposals/${id}/${kind}`, { method: 'POST' });
      if (!mounted.current || activeId.current !== id) return;
      setP(next); status.current = next.status; dirtyRef.current = false; setDirty(false);
    } catch (e) {
      if (mounted.current && activeId.current === id) setError(kind === 'voice' ? '声で直す画面を開けませんでした。' : kind === 'send' ? '送れませんでした。もう一度押すか、ダンに伝えてください' : '破棄できませんでした');
    } finally {
      if (mounted.current && activeId.current === id) {
        actionInFlight.current = false;
        setBusy(null);
      }
    }
  };

  return (
    <View style={[st.card, !pending && st.cardDone]}>
      <View style={st.head}>
        <Ionicons name={pending ? 'paper-plane-outline' : p.status === 'rejected' ? 'close-circle-outline' : 'checkmark-circle-outline'} size={15} color="#245e49" />
        <Text style={st.title} numberOfLines={1}>{channel} → {ad.to_name || ad.to || '相手'}</Text>
        {state ? <Text style={st.state}>{state}</Text> : null}
      </View>
      {ad.subject ? <Text style={st.subject} numberOfLines={2}>件名: {ad.subject}</Text> : null}
      {pending ? (
        <DraftBodyEditor style={st.body} value={body} editable={!busy}
          onFocus={() => { focused.current = true; }}
          onBlur={() => { focused.current = false; if (dirtyRef.current) void save(); else void load(); }}
          onChangeText={(t) => {
            setBody(t); bodyRef.current = t; dirtyRef.current = t !== base.current; setDirty(dirtyRef.current); setSaveState('');
            stopTimer();
            if (dirtyRef.current || saving.current) saveTimer.current = setTimeout(() => void save(), 700);
          }} />
      ) : (
        <Text style={[st.body, st.bodyRead]} selectable>{body}</Text>
      )}
      {ad.attachments?.length ? (
        <View style={{ gap: 2 }}>{ad.attachments.map((f) => <Text key={f.url} style={st.muted}>📎 {f.name}</Text>)}</View>
      ) : null}
      {error ? <Text style={st.error}>{error}</Text> : null}
      {pending ? (
        <View style={st.buttons}>
          {onVoiceEdit && <Pressable accessibilityRole="button" style={[st.btn, st.ghost]} disabled={!!busy} onPress={() => act('voice')}>
            <Text style={st.ghostText}>声で直す</Text>
          </Pressable>}
          <CopyBodyButton body={body} disabled={!!busy} />
          <Pressable style={({ pressed }) => [st.btn, st.ghost, pressed && st.pressed]} disabled={!!busy} onPress={() => act('discard')}>
            <Text style={st.ghostText}>{busy === 'discard' ? '破棄しています…' : '破棄'}</Text>
          </Pressable>
          <Pressable style={({ pressed }) => [st.btn, st.primary, (pressed || busy === 'send') && st.pressed]} disabled={!!busy} onPress={() => act('send')}>
            <Ionicons name="send" size={13} color="#ffffff" />
            <Text style={st.primaryText}>{busy === 'send' ? '送っています…' : dirty ? '直した文で送る' : '送信'}</Text>
          </Pressable>
        </View>
      ) : null}
    </View>
  );
}

const st = StyleSheet.create({
  productList: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  product: { width: 112, alignItems: 'center', padding: 7, gap: 4, backgroundColor: '#fff', borderRadius: 8 },
  productImage: { width: '100%', height: 80 },
  productName: { fontSize: 12, color: '#171717', textAlign: 'center' },
  storeLogo: { width: 64, height: 28 },
  card: { borderWidth: 1, borderColor: '#cfdcd5', backgroundColor: '#ffffff', borderRadius: 14, padding: 12, gap: 8, alignSelf: 'stretch' },
  cardDone: { backgroundColor: '#f6f8f7' },
  head: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  title: { flex: 1, fontSize: 14, fontWeight: '700', color: '#162e27' },
  state: { fontSize: 12, color: '#59685f' },
  subject: { fontSize: 13, color: '#3d4b44' },
  body: { minHeight: 80, borderWidth: 1, borderColor: '#dfe7e2', borderRadius: 10, padding: 10, fontSize: 15, lineHeight: 22, color: '#162e27', textAlignVertical: 'top', backgroundColor: '#fbfcfb' },
  bodyRead: { minHeight: 0, borderWidth: 0, padding: 0, backgroundColor: 'transparent', color: '#3d4b44' },
  buttons: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'flex-end', gap: 8 },
  btn: { flexDirection: 'row', alignItems: 'center', gap: 6, borderRadius: 999, paddingHorizontal: 14, paddingVertical: 8 },
  ghost: { borderWidth: 1, borderColor: '#cfdcd5' },
  ghostText: { color: '#59685f', fontSize: 13 },
  primary: { backgroundColor: '#245e49' },
  primaryText: { color: '#ffffff', fontSize: 13, fontWeight: '700' },
  pressed: { opacity: 0.6 },
  muted: { fontSize: 12, color: '#59685f' },
  error: { fontSize: 12, color: '#a2413b' },
  rows: { gap: 4 },
  row: { flexDirection: 'row', gap: 10 },
  rowLabel: { width: 84, fontSize: 13, color: '#59685f' },
  rowValue: { flex: 1, fontSize: 14, color: '#162e27', fontWeight: '600' },
  choice: { flexDirection: 'row', alignItems: 'center', gap: 8, borderWidth: 1, borderColor: '#dfe7e2', borderRadius: 10, paddingHorizontal: 10, paddingVertical: 8 },
  choiceOn: { borderColor: '#245e49', backgroundColor: '#eef4f0' },
  choiceText: { flex: 1, fontSize: 14, color: '#162e27' },
});
