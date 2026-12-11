import React, {useEffect, useRef, useState} from 'react';
import {AppState, NativeModules, PermissionsAndroid, Pressable, ScrollView, StyleSheet, Text, View} from 'react-native';

type Progress = {texts: string[]; saved: number[]};
type Clip = {capture: string; route: string; pcm: string};
type Step = 'load' | 'idle' | 'open' | 'read' | 'save' | 'retry' | 'error';
const recorder = NativeModules.PineBudsReading;
const path = '/pinebuds-reading';

export function PineBudsReadingScreen({request, onClose, inset}: {
  request: (path: string, options?: RequestInit) => Promise<any>; onClose: () => void; inset: number;
}) {
  const [data, setData] = useState<Progress>({texts: [], saved: []});
  const [step, setStep] = useState<Step>('load');
  const [message, setMessage] = useState('');
  const [route, setRoute] = useState('');
  const active = useRef(0);
  const busy = useRef(false);
  const pending = useRef<{number: number; clip: Clip} | null>(null);
  const n = data.texts.findIndex((_, i) => !data.saved.includes(i+1)) + 1;
  const complete = !!data.texts.length && !n;
  const finishSession = () => { active.current++; recorder.close(); busy.current = false; setRoute(''); };

  async function load() {
    const version = ++active.current;
    setStep('load');
    try {
      const result: Progress = await request(path);
      if (active.current !== version) return;
      setData(result);
      if (pending.current && result.saved.includes(pending.current.number)) pending.current = null;
      setStep(pending.current ? 'retry' : 'idle');
    } catch { if (active.current === version) { setMessage('保存した文を確認できません。通信を確認してください。'); setStep('error'); } }
  }
  useEffect(() => {
    void load();
    const subscription = AppState.addEventListener('change', state => {
      if (state === 'active') { void load(); return; }
      finishSession(); setStep('idle'); setMessage('');
    });
    return () => { subscription.remove(); active.current++; recorder.close(); };
  }, [request]);

  function stopWith(error: unknown) {
    finishSession();
    setMessage(error instanceof Error ? error.message : '録音できませんでした。');
    setStep('idle');
  }
  async function start() {
    if (busy.current) return;
    busy.current = true;
    setStep('open'); setMessage('');
    // Android can briefly pause the activity to show these permission prompts.
    try {
      const names = [PermissionsAndroid.PERMISSIONS.RECORD_AUDIO, PermissionsAndroid.PERMISSIONS.BLUETOOTH_CONNECT];
      const result = await PermissionsAndroid.requestMultiple(names);
      if (names.some(key => result[key] !== 'granted')) throw Error('マイクと付近のデバイスの使用を許可してください。');
      if (!mounted.current || AppState.currentState !== 'active') return;
      const version = ++active.current;
      busy.current = true; setStep('open');
      const name = await recorder.open();
      if (active.current !== version) return;
      setRoute(name);
      await recorder.begin();
      if (active.current === version) setStep('read');
    } catch (e) { if (mounted.current) stopWith(e); }
    finally { busy.current = false; }
  }
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  async function save() {
    if (busy.current) return;
    busy.current = true;
    const version = active.current;
    setStep('save'); setMessage('');
    try {
      if (!pending.current) {
        const clip: Clip = await recorder.finish();
        if (active.current !== version) return;
        pending.current = {number: n, clip};
      }
      const entry = pending.current;
      const result = await request(path + '/' + entry.number, {method:'PUT', body: JSON.stringify(entry.clip)});
      if (result.saved !== entry.number) throw Error('保存先を確認できませんでした。');
      pending.current = null;
      if (active.current !== version) return;
      const saved = [...new Set([...data.saved, entry.number])];
      setData({...data, saved});
      if (saved.length === data.texts.length || !route) { finishSession(); setStep('idle'); }
      else { await recorder.begin(); if (active.current === version) setStep('read'); }
    } catch (e) {
      if (active.current !== version) return;
      const status = (e as {status?:number})?.status;
      if (pending.current && status !== 422 && status !== 409) {
        finishSession(); setMessage('通信が途切れました。今の録音をもう一度保存できます。'); setStep('retry');
      } else {
        pending.current = null;
        if (status === 409) { finishSession(); await load(); } else stopWith(e);
      }
    } finally { busy.current = false; }
  }
  async function redo() {
    if (busy.current) return;
    busy.current = true;
    try { await recorder.begin(); setMessage('同じ文をもう一度読んでください。'); }
    catch (e) { stopWith(e); } finally { busy.current = false; }
  }
  const reading = step === 'read';
  const label = ({load:'記録を確認中…', idle:'録音を始める', open:'マイクを確認中…', read:'読めた · 次の文へ', save:'保存中…', retry:'同じ録音を保存する', error:'読み込み直す'})[step];
  const disabled = ['load','open','save'].includes(step);
  return <ScrollView style={s.page} contentContainerStyle={[s.body,{paddingTop:inset+12}]}>
    <Pressable accessibilityRole="button" onPress={onClose}><Text style={s.back}>‹　設定に戻る</Text></Pressable>
    <Text style={s.title}>ヒソヒソ声の読み上げ</Text>
    <Text style={s.count}>{data.saved.length} / {data.texts.length || 300} 文を保存</Text>
    <View style={s.track}><View style={[s.fill,{width:`${100*data.saved.length/(data.texts.length||300)}%`}]}/></View>
    {complete ? <Text style={s.sentence}>全ての文を自宅のMacに保存しました。</Text> : <>
      <Text style={s.hint}>{reading ? route+' で録音中' : 'S25にPineBuds Proをつなぎ、通話で使いたい小ささの声で読んでください。'}</Text>
      <View style={s.card}><Text style={s.sentence}>{data.texts[n-1] || '読み上げる文を準備しています。'}</Text></View>
      <Text accessibilityLiveRegion="polite" style={s.message}>{message || (reading ? '読み終えたら「次の文へ」を押してください。' : '一文ごとに保存します。途中で閉じても続きから読めます。')}</Text>
      <Pressable accessibilityRole="button" disabled={disabled} style={[s.button,disabled && {opacity:0.55}]} onPress={step === 'error' ? load : reading || step === 'retry' ? save : start}><Text style={s.buttonText}>{label}</Text></Pressable>
      {reading && <Pressable accessibilityRole="button" style={s.secondary} onPress={redo}><Text style={s.back}>今の文を読み直す</Text></Pressable>}
    </>}
  </ScrollView>;
}
const s = StyleSheet.create({
  page:{flex:1,backgroundColor:'#f6f7f1'}, body:{padding:24,paddingBottom:48},back:{color:'#225d49',fontSize:16,paddingVertical:10},
  title:{fontSize:27,fontWeight:'700',color:'#17382e',marginTop:27},count:{fontSize:15,color:'#395548',marginTop:16},
  track:{height:5,backgroundColor:'#dbe2d8',borderRadius:4,marginTop:10},fill:{height:5,backgroundColor:'#367557',borderRadius:4},
  hint:{fontSize:16,lineHeight:25,color:'#384e42',marginTop:34},card:{minHeight:150,justifyContent:'center',paddingVertical:20},
  sentence:{fontSize:34,lineHeight:49,fontWeight:'600',color:'#122c23'},message:{fontSize:15,lineHeight:23,color:'#3d5548',marginBottom:16},
  button:{backgroundColor:'#235e46',borderRadius:14,padding:17,alignItems:'center'},buttonText:{fontSize:18,fontWeight:'600',color:'#fff'},
  secondary:{alignSelf:'center',padding:8},
});
