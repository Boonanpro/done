import { useEffect, useRef, useState } from 'react';
import { ActivityIndicator, AppState, NativeModules, Platform, Pressable, Text, View } from 'react-native';
import { WebView } from 'react-native-webview';

export function VoiceDraftView({ entry, page }: { entry: string; page: string }) {
  const [foreground, setForeground] = useState(AppState.currentState !== 'background');
  const [state, setState] = useState<'waiting' | 'ready' | 'error'>('waiting');
  const [attempt, setAttempt] = useState(0);
  const entered = useRef(false);
  const source = useRef(entry);
  useEffect(() => {
    const sub = AppState.addEventListener('change', value => setForeground(value === 'active'));
    return () => sub.remove();
  }, []);
  useEffect(() => {
    if (!foreground) { setState('waiting'); return; }
    source.current = entered.current ? page : entry;
    if (Platform.OS !== 'android') { setState('ready'); return; }
    let closed = false;
    let held: string | undefined;
    const audio = NativeModules.DanVoiceCall;
    setState('waiting');
    audio.acquireDraftMicrophone().then((lease: string) => {
      if (closed) { audio.releaseDraftMicrophone(lease); return; }
      held = lease;
      setState('ready');
    }).catch(() => { if (!closed) setState('error'); });
    return () => { closed = true; if (held) audio.releaseDraftMicrophone(held); };
  }, [entry, page, foreground, attempt]);
  if (!foreground || state === 'waiting') return <ActivityIndicator accessibilityLabel="マイクを準備中" />;
  if (state === 'error') return <View style={{ padding: 16 }}>
    <Text>マイクを準備できませんでした。通話中なら、終了してから試してください。</Text>
    <Pressable accessibilityRole="button" onPress={() => setAttempt(value => value + 1)}><Text>もう一度試す</Text></Pressable>
  </View>;
  return <WebView source={{ uri: source.current }} style={{ flex: 1 }} startInLoadingState
    onNavigationStateChange={nav => { if (nav.url === page) entered.current = true; }}
    originWhitelist={[new URL(page).origin]} allowFileAccess={false}
    allowsInlineMediaPlayback mediaPlaybackRequiresUserAction={false} domStorageEnabled />;
}
