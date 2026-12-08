import React, {useEffect, useState} from 'react';
import {Pressable, StyleSheet, Text, View} from 'react-native';
import {useVideoPlayer} from 'expo-video';
import {useEvent} from 'expo';
import {Ionicons} from '@expo/vector-icons';
import {ui} from './ui-language';

/**
 * 吹き出しの中の音声（[添付ファイル: 名前.m4a (/api/v1/files/…)]）を、その場で聞ける再生欄にする。
 * 押してもブラウザやダウンロードに飛ばない（2026-12-08 本人「ダウンロードしなくても普通に聴けるようにしろ」）。
 * 再生の仕組み（expo-video のプレイヤー。音声だけの住所も鳴らせる）は、初めて▶を押した時にだけ作る:
 * 会話に音声がたくさん並んでも、押していない物は何も読まない。
 */
export const AUDIO_FILE=/\.(mp3|wav|m4a|aac|ogg|oga|flac|opus|weba)(?:[?#].*)?$/i;

function clock(sec:number){
 if(!Number.isFinite(sec)||sec<0)sec=0;
 const s=Math.floor(sec);
 return `${Math.floor(s/60)}:${String(s%60).padStart(2,'0')}`;
}

export function ChatAudio({name,url,mine=false}:{name:string;url:string;mine?:boolean}){
 const [active,setActive]=useState(false);
 const color='#315c4c';
 return <View style={[s.card,mine&&s.mine]}>
  <Text style={s.name} numberOfLines={1}>{name}</Text>
  {active?<Player url={url} color={color}/>:
   <Pressable accessibilityRole="button" accessibilityLabel={ui('Play audio','音声を再生')} onPress={()=>setActive(true)} style={s.row} hitSlop={8}>
    <Ionicons name="play-circle" size={36} color={color}/>
    <View style={s.track}/>
    <Text style={s.time}>0:00</Text>
   </Pressable>}
 </View>;
}

function Player({url,color}:{url:string;color:string}){
 const player=useVideoPlayer(url,p=>{p.loop=false;p.timeUpdateEventInterval=0.25;p.play()});
 const {isPlaying}=useEvent(player,'playingChange',{isPlaying:player.playing});
 const {currentTime}=useEvent(player,'timeUpdate',{currentTime:player.currentTime,currentLiveTimestamp:null,currentOffsetFromLive:null,bufferedPosition:0});
 const {status}=useEvent(player,'statusChange',{status:player.status});
 const [width,setWidth]=useState(1);
 const duration=player.duration||0;
 const ended=duration>0&&currentTime>=duration-0.15&&!isPlaying;
 useEffect(()=>()=>{try{player.pause()}catch{}},[player]);
 const toggle=()=>{
  if(isPlaying){player.pause();return}
  if(ended)player.currentTime=0;
  player.play();
 };
 const seek=(x:number)=>{if(duration>0)player.currentTime=Math.max(0,Math.min(duration,duration*x/width))};
 const ratio=duration>0?Math.min(1,currentTime/duration):0;
 return <View style={s.row}>
  <Pressable accessibilityRole="button" accessibilityLabel={isPlaying?ui('Pause','一時停止'):ui('Play','再生')} onPress={toggle} hitSlop={8}>
   <Ionicons name={status==='error'?'alert-circle':isPlaying?'pause-circle':'play-circle'} size={36} color={color}/>
  </Pressable>
  <Pressable style={s.trackHit} onLayout={e=>setWidth(Math.max(1,e.nativeEvent.layout.width))} onPress={e=>seek(e.nativeEvent.locationX)}>
   <View style={s.track}><View style={[s.fill,{width:`${ratio*100}%`,backgroundColor:color}]}/></View>
  </Pressable>
  <Text style={s.time}>{status==='error'?ui('Error','再生できません'):`${clock(currentTime)} / ${clock(duration)}`}</Text>
 </View>;
}

const s=StyleSheet.create({
 card:{minWidth:240,maxWidth:300,borderRadius:12,borderWidth:1,borderColor:'#dbe2da',backgroundColor:'#fff',paddingHorizontal:12,paddingVertical:8,gap:4},
 mine:{backgroundColor:'#ebe4d8',borderColor:'#d2c8b8'},
 name:{fontSize:13,color:'#33433c'},
 row:{flexDirection:'row',alignItems:'center',gap:8},
 trackHit:{flex:1,paddingVertical:10},
 track:{flex:1,height:4,borderRadius:2,backgroundColor:'#d8e2dd',overflow:'hidden'},
 fill:{height:4},
 time:{fontSize:12,color:'#5c6b64',fontVariant:['tabular-nums']},
});
