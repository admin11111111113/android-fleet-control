// Android Fleet Control - remote-control mobile app (React Native).
// Reads fleet state from the Cloudflare Worker and sends commands to the fleet PCs.
import React, { useState, useEffect, Component } from 'react';
import {
  View, Text, StyleSheet, TouchableOpacity, ScrollView, TextInput, Alert,
  ActivityIndicator, RefreshControl, KeyboardAvoidingView, Platform,
  TouchableWithoutFeedback, Keyboard,
} from 'react-native';
import LinearGradient from 'react-native-linear-gradient';

// ─── Config ──────────────────────────────────────────────────────────────────
const SERVER = 'https://fleet-control.example.workers.dev';   // your Worker URL
const API_TOKEN = '';                                          // same as the Worker API_TOKEN secret
const TZ_OFFSET_HOURS = 0;                                     // fleet clock = UTC + offset (match fleet_config.json)
const FLEETS = [
  { id: 'fleet1', name: 'Fleet 1' },
  { id: 'fleet2', name: 'Fleet 2' },
];
const GROUPS = [                                               // match "groups" in fleet_config.json
  { id: 'group_a', label: 'Group A', color: '#16a34a' },
  { id: 'group_b', label: 'Group B', color: '#2563eb' },
];
const OFFLINE_AFTER_SEC = 120;   // agent pushes every 30 s
const HOT_TEMP_C = 45;

const HEADERS = { 'Content-Type': 'application/json', ...(API_TOKEN ? { Authorization: `Bearer ${API_TOKEN}` } : {}) };

function fleetClock() {
  const now = new Date();
  const t = new Date(now.getTime() + TZ_OFFSET_HOURS * 3600e3 + now.getTimezoneOffset() * 60e3);
  return [t.getHours(), t.getMinutes(), t.getSeconds()].map(v => String(v).padStart(2, '0')).join(':');
}

const STATUS_STYLE = {
  running:   { color: '#4ade80', label: '▶ running' },
  pending:   { color: '#fbbf24', label: '⏳ pending' },
  done:      { color: '#60a5fa', label: '✅ done' },
  cancelled: { color: '#6b7280', label: '✕ cancelled' },
};

class ErrorBoundary extends Component {
  constructor(props) { super(props); this.state = { error: null }; }
  static getDerivedStateFromError(e) { return { error: e }; }
  render() {
    if (this.state.error) return (
      <View style={{flex:1, backgroundColor:'#0f172a', justifyContent:'center', alignItems:'center', padding:24}}>
        <Text style={{color:'#fff', fontSize:14, textAlign:'center'}}>{this.state.error?.toString()}</Text>
      </View>
    );
    return this.props.children;
  }
}

function isFleetOnline(fs) {
  return Boolean(fs?._ts) && (Date.now() / 1000 - fs._ts) < OFFLINE_AFTER_SEC;
}

export default function App() {
  const [fleetStates, setFleetStates] = useState({});
  const [selectedFleet, setSelectedFleet] = useState(FLEETS[0].id);
  const [selectedGroup, setSelectedGroup] = useState(GROUPS[0].id);
  const [tab, setTab] = useState('devices');
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [clock, setClock] = useState(fleetClock());
  const [url, setUrl] = useState('');
  const [timeFrom, setTimeFrom] = useState('');
  const [timeTo, setTimeTo] = useState('');
  const [schedFleet, setSchedFleet] = useState(FLEETS[0].id);
  const [expanded, setExpanded] = useState(null);
  const [expandedFleet, setExpandedFleet] = useState(null);

  useEffect(() => {
    const iv = setInterval(() => setClock(fleetClock()), 1000);
    return () => clearInterval(iv);
  }, []);

  useEffect(() => {
    fetchAll();
    const iv = setInterval(fetchAll, 5000);
    return () => clearInterval(iv);
  }, []);

  async function fetchAll() {
    try {
      const results = await Promise.all(FLEETS.map(f =>
        fetch(`${SERVER}/fleet/state?id=${f.id}`, { headers: HEADERS })
          .then(r => r.json()).catch(() => null)));
      setFleetStates(prev => {
        const next = { ...prev };
        FLEETS.forEach((f, i) => { if (results[i]) next[f.id] = mergeState(prev[f.id], results[i]); });
        return next;
      });
    } catch {}
  }

  // Keep the last known device list if a state push arrives without one
  function mergeState(prev, next) {
    if (!prev) return next;
    if ((!next.devices || next.devices.length === 0) && prev.devices?.length > 0) {
      return { ...next, devices: prev.devices };
    }
    return next;
  }

  async function onRefresh() { setRefreshing(true); await fetchAll(); setRefreshing(false); }

  async function postCmd(body) {
    const r = await fetch(`${SERVER}/fleet/cmd`, { method: 'POST', headers: HEADERS, body: JSON.stringify({ ts: Date.now(), ...body }) });
    const resp = await r.json();
    if (!resp.ok) throw new Error(resp.error || 'request failed');
  }

  async function sendCmd(cmd, data = {}, fleetId = null, groupId = null) {
    setLoading(true);
    try {
      await postCmd({ fleet: fleetId || selectedFleet, group: groupId || selectedGroup, cmd, ...data });
      await fetchAll();
      return true;
    } catch (e) {
      Alert.alert('Error', String(e.message || 'Server unavailable'));
      return false;
    } finally { setLoading(false); }
  }

  function confirm(title, text, onYes, destructive = false) {
    Alert.alert(title, text, [
      { text: 'Cancel', style: 'cancel' },
      { text: 'Yes', style: destructive ? 'destructive' : 'default', onPress: onYes },
    ]);
  }

  function handleStopAll() {
    confirm('Stop everything?', 'Stop all groups on every fleet?', async () => {
      if (await sendCmd('stop', {}, 'all', 'all')) Alert.alert('✅', 'All fleets stopped');
    }, true);
  }

  async function handleSchedule() {
    if (!url.trim()) { Alert.alert('Error', 'Enter a URL'); return; }
    if (!timeFrom.trim() || !timeTo.trim()) { Alert.alert('Error', 'Enter the time window'); return; }
    const targets = schedFleet === 'all' ? FLEETS.map(f => f.id) : [schedFleet];
    setLoading(true);
    try {
      await Promise.all(targets.map(fid => postCmd({
        fleet: fid, group: selectedGroup, cmd: 'schedule',
        url: url.trim(), t_start: timeFrom.trim(), t_end: timeTo.trim(),
      })));
      await fetchAll();
      Alert.alert('✅', `${timeFrom}–${timeTo} on ${targets.length} fleet(s)`);
      setTimeFrom(''); setTimeTo('');
    } catch (e) { Alert.alert('Error', String(e.message || 'Server unavailable')); }
    setLoading(false);
  }

  // ── Derived data ───────────────────────────────────────────────────────────
  const fleet = fleetStates[selectedFleet];
  const fleetOffline = !isFleetOnline(fleet);
  const devices = fleet?.devices || [];
  const devOnline = fleet?.devices_online || 0;
  const groupState = fleet?.groups?.[selectedGroup];
  const isRunning = groupState?.status === 'running';

  // Same task scheduled on several fleets → one row
  const taskMap = new Map();
  FLEETS.forEach(f => {
    const groups = fleetStates[f.id]?.groups || {};
    Object.entries(groups).forEach(([gid, g]) => {
      (g.tasks || []).forEach(t => {
        const key = `${gid}|${t.id}`;
        const ex = taskMap.get(key);
        if (ex) {
          ex.fleets.push(f.id);
          ex.totalDevs += t.devices || 0;
          if (t.status === 'running') ex.task = t;
        } else {
          taskMap.set(key, { key, group: gid, task: t, fleets: [f.id], totalDevs: t.devices || 0 });
        }
      });
    });
  });
  const allTasks = Array.from(taskMap.values())
    .sort((a, b) => `${a.task.date}${a.task.t_start}`.localeCompare(`${b.task.date}${b.task.t_start}`));

  function taskCmd(item, cmd) {
    const data = { url: item.task.url, t_start: item.task.t_start || '' };
    return Promise.all(item.fleets.map(fid => sendCmd(cmd, data, fid, item.group)));
  }

  return (
    <KeyboardAvoidingView style={{flex:1}} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
    <ErrorBoundary>
      <View style={s.root}>

        {/* Header */}
        <LinearGradient colors={['#0f172a', '#1e293b']} style={s.header}>
          <View>
            <Text style={s.appTitle}>Fleet Control</Text>
            <Text style={s.appClock}>{clock}</Text>
          </View>
          <TouchableOpacity style={s.stopAllBtn} onPress={handleStopAll}>
            <Text style={s.stopAllTxt}>⛔ Stop all</Text>
          </TouchableOpacity>
        </LinearGradient>

        {/* Fleet cards: PC (agent) status + devices status, PC-level actions */}
        <View style={s.fleetRow}>
          {FLEETS.map(f => {
            const fs = fleetStates[f.id];
            const pcOn = isFleetOnline(fs);
            const devsOn = pcOn && (fs?.devices_online || 0) > 0;
            const isSel = selectedFleet === f.id;
            return (
              <TouchableOpacity key={f.id} style={[s.fleetCard, isSel && s.fleetCardActive]}
                onPress={() => { setSelectedFleet(f.id); setExpandedFleet(expandedFleet === f.id ? null : f.id); }}>
                <View style={s.fleetCardRow}>
                  <View style={[s.dot, {backgroundColor: devsOn ? '#16a34a' : '#4b5563'}]} />
                  <Text style={[s.fleetCardLabel, isSel && {color:'#fff'}]}>{f.name}</Text>
                  <Text style={[s.fleetCardStatus, {color: devsOn ? '#4ade80' : '#9ca3af'}]}>
                    {pcOn ? `${fs?.devices_online || 0} dev` : 'offline'}
                  </Text>
                </View>
                <View style={s.fleetCardDivider} />
                <View style={s.fleetCardRow}>
                  <View style={[s.dot, {backgroundColor: pcOn ? '#16a34a' : '#4b5563'}]} />
                  <Text style={[s.fleetCardLabel, {fontSize:11}]}>PC</Text>
                  <Text style={[s.fleetCardStatus, {color: pcOn ? '#4ade80' : '#ef4444'}]}>{pcOn ? 'online' : 'offline'}</Text>
                </View>
                {expandedFleet === f.id && (
                  <View style={s.fleetCardBtns}>
                    {[['restart_adb', 'ADB', 'Restart ADB'], ['restart_app', 'App', 'Restart the fleet app'], ['reboot_pc', 'PC', 'Reboot the PC']]
                      .map(([cmd, label, title]) => (
                        <TouchableOpacity key={cmd} style={s.fleetActionBtn}
                          onPress={() => confirm(`${title}?`, `${f.name}`, () => sendCmd(cmd, {}, f.id), cmd === 'reboot_pc')}>
                          <Text style={s.fleetActionTxt}>{label}</Text>
                        </TouchableOpacity>
                      ))}
                  </View>
                )}
              </TouchableOpacity>
            );
          })}
        </View>

        {/* Selected fleet status */}
        {fleetOffline ? (
          <View style={s.offlineBar}>
            <Text style={s.offlineTxt}>⚠️ Fleet PC is offline: commands will not be delivered</Text>
          </View>
        ) : (
          <View style={s.statusRow}>
            <View style={s.statusItem}>
              <View style={[s.dot, {backgroundColor: isRunning ? '#16a34a' : '#4b5563'}]} />
              <Text style={[s.statusItemTxt, {color: isRunning ? '#4ade80' : '#9ca3af'}]}>
                {groupState?.label || selectedGroup}: {groupState?.status || 'stopped'}
              </Text>
            </View>
            <View style={s.statusDivider} />
            <Text style={[s.statusItemTxt, {color:'#64748b'}]}>{devOnline} / {devices.length} online</Text>
          </View>
        )}

        {/* Tabs */}
        <View style={s.tabs}>
          {[['devices', '📱 Devices'], ['schedule', '⏰ Schedule'], ['tasks', '📋 Tasks']].map(([id, label]) => (
            <TouchableOpacity key={id} style={[s.tabBtn, tab === id && s.tabBtnActive]}
              onPress={() => { setTab(id); if (id === 'devices') fetchAll(); }}>
              <Text style={[s.tabTxt, tab === id && {color:'#fff'}]}>{label}</Text>
            </TouchableOpacity>
          ))}
        </View>

        <ScrollView style={{flex:1}} showsVerticalScrollIndicator={false}
          keyboardShouldPersistTaps="handled" keyboardDismissMode="on-drag"
          refreshControl={<RefreshControl refreshing={refreshing} onRefresh={onRefresh} tintColor="#fff" />}>

          {/* ══ DEVICES ══ */}
          {tab === 'devices' && (
            <View style={s.section}>
              {devices.length === 0 ? (
                <View style={s.empty}>
                  <Text style={s.emptyBig}>{devOnline}</Text>
                  <Text style={s.emptySub}>devices online</Text>
                  <Text style={s.emptyHint}>Pull down to refresh</Text>
                </View>
              ) : (
                <View style={s.phoneList}>
                  <View style={s.tableHead}>
                    <Text style={[s.thTxt, {width:52}]}>Status</Text>
                    <Text style={[s.thTxt, {flex:1}]}>Device</Text>
                    <Text style={[s.thTxt, {width:44}]}>Bat</Text>
                    <Text style={[s.thTxt, {width:50}]}>Temp</Text>
                  </View>
                  {devices.map(dev => {
                    const hot = dev.temp != null && dev.temp >= HOT_TEMP_C;
                    const isOpen = expanded === dev.serial;
                    return (
                      <TouchableOpacity key={dev.serial} onPress={() => setExpanded(isOpen ? null : dev.serial)}
                        style={[s.phoneRow, {borderLeftColor: hot ? '#f59e0b' : dev.online ? '#16a34a' : '#374151'}]}>
                        <View style={[s.badge, {backgroundColor: dev.online ? '#14532d' : '#1f2937'}]}>
                          <Text style={[s.badgeTxt, {color: dev.online ? '#4ade80' : '#6b7280'}]}>{dev.online ? 'ON' : 'OFF'}</Text>
                        </View>
                        <View style={{flex:1}}>
                          <View style={{flexDirection:'row', alignItems:'center'}}>
                            <Text style={[s.cellTxt, {flex:1}]} numberOfLines={1}>{dev.name || dev.serial}</Text>
                            <Text style={[s.cellTxt, {width:44, color:'#60a5fa'}]}>
                              {dev.battery != null ? `${dev.charging ? '⚡' : ''}${dev.battery}%` : '--'}
                            </Text>
                            <Text style={[s.cellTxt, {width:50, color: hot ? '#ef4444' : '#f97316'}]}>
                              {dev.temp != null ? `${dev.temp}°C` : '--'}
                            </Text>
                          </View>
                          <Text style={s.cellSub}>{dev.model}</Text>
                          {isOpen && (
                            <TouchableOpacity style={s.rebootBtn}
                              onPress={() => confirm('Reboot device?', dev.name || dev.serial, async () => {
                                await sendCmd('reboot_device', { serial: dev.serial });
                                setExpanded(null);
                              })}>
                              <Text style={s.rebootTxt}>🔁 Reboot this device</Text>
                            </TouchableOpacity>
                          )}
                        </View>
                      </TouchableOpacity>
                    );
                  })}
                </View>
              )}
              {devices.length > 0 && (
                <TouchableOpacity style={s.rebootBtn}
                  onPress={() => confirm('Reboot all devices?', FLEETS.find(f => f.id === selectedFleet)?.name, () => sendCmd('reboot_all'), true)}>
                  <Text style={s.rebootTxt}>🔁 Reboot all devices</Text>
                </TouchableOpacity>
              )}
            </View>
          )}

          {/* ══ SCHEDULE ══ */}
          {tab === 'schedule' && (
            <TouchableWithoutFeedback onPress={Keyboard.dismiss}>
              <View style={s.section}>
                <Text style={s.fieldLabel}>Group</Text>
                <View style={s.pillRow}>
                  {GROUPS.map(g => (
                    <TouchableOpacity key={g.id}
                      style={[s.pill, selectedGroup === g.id && {backgroundColor: g.color, borderColor: g.color}]}
                      onPress={() => setSelectedGroup(g.id)}>
                      <Text style={[s.pillTxt, selectedGroup === g.id && {color:'#fff'}]}>{g.label}</Text>
                    </TouchableOpacity>
                  ))}
                </View>
                <View style={s.field}>
                  <Text style={s.fieldLabel}>URL</Text>
                  <TextInput style={s.input} placeholder="https://example.com/page" placeholderTextColor="#4b5563"
                    value={url} onChangeText={setUrl} autoCapitalize="none" keyboardType="url" blurOnSubmit={false} />
                </View>
                <View style={{flexDirection:'row', marginBottom:12}}>
                  <View style={[s.field, {flex:1}]}>
                    <Text style={s.fieldLabel}>From (HH:MM)</Text>
                    <TextInput style={s.input} placeholder="09:00" placeholderTextColor="#4b5563" value={timeFrom}
                      onChangeText={setTimeFrom} keyboardType="numbers-and-punctuation" blurOnSubmit={false} />
                  </View>
                  <View style={{width:12}} />
                  <View style={[s.field, {flex:1}]}>
                    <Text style={s.fieldLabel}>To (HH:MM)</Text>
                    <TextInput style={s.input} placeholder="12:00" placeholderTextColor="#4b5563" value={timeTo}
                      onChangeText={setTimeTo} keyboardType="numbers-and-punctuation" blurOnSubmit={false} />
                  </View>
                </View>
                <Text style={s.fieldLabel}>Send to</Text>
                <View style={s.pillRow}>
                  {[...FLEETS.map(f => [f.id, f.name]), ['all', 'All']].map(([id, label]) => (
                    <TouchableOpacity key={id}
                      style={[s.pill, schedFleet === id && {backgroundColor:'#2563eb', borderColor:'#2563eb'}]}
                      onPress={() => setSchedFleet(id)}>
                      <Text style={[s.pillTxt, schedFleet === id && {color:'#fff'}]}>{label}</Text>
                    </TouchableOpacity>
                  ))}
                </View>
                <TouchableOpacity style={[s.schedBtn, {backgroundColor: GROUPS.find(g => g.id === selectedGroup)?.color}]}
                  onPress={handleSchedule}>
                  <Text style={s.schedBtnTxt}>▶ Schedule</Text>
                </TouchableOpacity>
                <Text style={s.hint}>Fleet clock {clock}. If the start time has passed, the task runs tomorrow.</Text>
              </View>
            </TouchableWithoutFeedback>
          )}

          {/* ══ TASKS ══ */}
          {tab === 'tasks' && (
            <View style={s.section}>
              {allTasks.length === 0 ? (
                <View style={s.empty}>
                  <Text style={s.emptySub}>No tasks</Text>
                  <Text style={s.emptyHint}>Scheduled and running tasks appear here</Text>
                </View>
              ) : allTasks.map(item => {
                const t = item.task;
                const st = STATUS_STYLE[t.status] || STATUS_STYLE.cancelled;
                const g = GROUPS.find(x => x.id === item.group);
                const isOpen = expanded === item.key;
                const win = t.t_start ? `${t.t_start}–${t.t_end}` : 'manual';
                const date = t.date ? `${t.date.slice(8, 10)}.${t.date.slice(5, 7)}` : '';
                const fleetsLabel = item.fleets.map(fid => FLEETS.find(f => f.id === fid)?.name || fid).join(', ');
                return (
                  <TouchableOpacity key={item.key} style={s.historyRow} onPress={() => setExpanded(isOpen ? null : item.key)}>
                    <View style={[s.historyDot, {backgroundColor: st.color}]} />
                    <View style={{flex:1}}>
                      <Text style={s.historyMain}>
                        <Text style={{color: g?.color || '#94a3b8', fontWeight:'800'}}>{g?.label || item.group} 📱{item.totalDevs}</Text>
                        {`  ${t.label}  ${date}  ${win}`}
                      </Text>
                      <Text style={{color:'#64748b', fontSize:10}}>{fleetsLabel}</Text>
                      <Text style={[s.historyStatus, {color: st.color}]}>{st.label}</Text>
                      {isOpen && (
                        <View style={s.historyActions}>
                          <TouchableOpacity style={[s.historyBtn, {backgroundColor:'#7f1d1d'}]}
                            onPress={async () => { await taskCmd(item, 'cancel_task'); setExpanded(null); }}>
                            <Text style={s.historyBtnTxt}>⏹ Cancel</Text>
                          </TouchableOpacity>
                          <TouchableOpacity style={[s.historyBtn, {backgroundColor:'#450a0a'}]}
                            onPress={() => confirm('Delete task?', 'Remove it from the history?', async () => {
                              await taskCmd(item, 'delete_task'); setExpanded(null);
                            }, true)}>
                            <Text style={s.historyBtnTxt}>🗑 Delete</Text>
                          </TouchableOpacity>
                        </View>
                      )}
                    </View>
                  </TouchableOpacity>
                );
              })}
            </View>
          )}

          <View style={{height:40}} />
        </ScrollView>

        {loading && (
          <View style={s.loadingOverlay}>
            <ActivityIndicator color="#fff" size="large" />
          </View>
        )}
      </View>
    </ErrorBoundary>
    </KeyboardAvoidingView>
  );
}

const s = StyleSheet.create({
  root: {flex:1, backgroundColor:'#0f172a'},
  header: {paddingTop:52, paddingBottom:14, paddingHorizontal:16, flexDirection:'row', justifyContent:'space-between', alignItems:'center'},
  appTitle: {fontSize:22, fontWeight:'900', color:'#f1f5f9'},
  appClock: {fontSize:14, fontWeight:'700', color:'#60a5fa', marginTop:2},
  stopAllBtn: {backgroundColor:'#7f1d1d', borderRadius:10, paddingHorizontal:12, paddingVertical:8, borderWidth:1, borderColor:'#dc2626'},
  stopAllTxt: {color:'#fca5a5', fontWeight:'800', fontSize:12},
  fleetRow: {flexDirection:'row', paddingHorizontal:16, gap:10, marginTop:12, marginBottom:8},
  fleetCard: {flex:1, backgroundColor:'#1e293b', borderRadius:14, padding:10, borderWidth:1, borderColor:'#334155'},
  fleetCardActive: {borderColor:'#60a5fa', backgroundColor:'#1e3a5f'},
  fleetCardRow: {flexDirection:'row', alignItems:'center', gap:6},
  fleetCardLabel: {flex:1, fontSize:12, fontWeight:'700', color:'#94a3b8'},
  fleetCardStatus: {fontSize:11, fontWeight:'600'},
  fleetCardDivider: {height:1, backgroundColor:'#334155', marginVertical:6},
  fleetCardBtns: {flexDirection:'row', gap:6, marginTop:8, justifyContent:'space-between'},
  fleetActionBtn: {flex:1, backgroundColor:'#0f172a', borderRadius:8, paddingVertical:6, alignItems:'center', borderWidth:1, borderColor:'#dc2626'},
  fleetActionTxt: {fontSize:11, fontWeight:'700', color:'#dc2626'},
  dot: {width:10, height:10, borderRadius:5},
  offlineBar: {marginHorizontal:16, backgroundColor:'#7f1d1d', borderRadius:12, padding:12, alignItems:'center', borderWidth:1, borderColor:'#dc2626', marginBottom:8},
  offlineTxt: {color:'#fca5a5', fontWeight:'800', fontSize:13},
  statusRow: {marginHorizontal:16, backgroundColor:'#1e293b', borderRadius:12, padding:10, flexDirection:'row', alignItems:'center', borderWidth:1, borderColor:'#334155', marginBottom:8},
  statusItem: {flex:1, flexDirection:'row', alignItems:'center', gap:6},
  statusItemTxt: {fontSize:12, fontWeight:'700'},
  statusDivider: {width:1, height:16, backgroundColor:'#334155', marginHorizontal:8},
  tabs: {flexDirection:'row', borderBottomWidth:1, borderBottomColor:'#1e293b', marginHorizontal:16},
  tabBtn: {flex:1, paddingVertical:10, alignItems:'center', borderBottomWidth:2, borderBottomColor:'transparent'},
  tabBtnActive: {borderBottomColor:'#60a5fa'},
  tabTxt: {fontSize:11, fontWeight:'700', color:'#64748b'},
  section: {padding:16},
  empty: {backgroundColor:'#1e293b', borderRadius:14, padding:24, alignItems:'center', marginBottom:16, borderWidth:1, borderColor:'#334155'},
  emptyBig: {fontSize:48, fontWeight:'900', color:'#4ade80'},
  emptySub: {fontSize:16, color:'#94a3b8', fontWeight:'700', marginTop:4},
  emptyHint: {fontSize:11, color:'#475569', marginTop:8, textAlign:'center'},
  phoneList: {backgroundColor:'#1e293b', borderRadius:14, marginBottom:16, borderWidth:1, borderColor:'#334155', overflow:'hidden'},
  tableHead: {flexDirection:'row', padding:8, backgroundColor:'#0f172a', borderBottomWidth:1, borderBottomColor:'#334155'},
  thTxt: {fontSize:10, fontWeight:'700', color:'#475569'},
  phoneRow: {flexDirection:'row', alignItems:'center', padding:10, borderBottomWidth:1, borderBottomColor:'#0f172a', borderLeftWidth:3},
  badge: {borderRadius:4, paddingVertical:3, alignItems:'center', marginRight:8, width:44},
  badgeTxt: {fontSize:10, fontWeight:'900'},
  cellTxt: {fontSize:12, color:'#e2e8f0', fontWeight:'600'},
  cellSub: {fontSize:10, color:'#475569', marginTop:1},
  rebootBtn: {marginTop:8, backgroundColor:'#1f2937', borderRadius:8, padding:8, alignItems:'center', borderWidth:1, borderColor:'#dc2626'},
  rebootTxt: {color:'#dc2626', fontWeight:'700', fontSize:12},
  field: {marginBottom:12},
  fieldLabel: {fontSize:11, fontWeight:'700', color:'#64748b', marginBottom:6, letterSpacing:0.5},
  input: {backgroundColor:'#1e293b', borderRadius:12, padding:14, color:'#f1f5f9', fontSize:14, borderWidth:1, borderColor:'#334155'},
  pillRow: {flexDirection:'row', gap:8, marginBottom:12},
  pill: {flex:1, backgroundColor:'#1e293b', borderRadius:12, padding:10, alignItems:'center', borderWidth:1.5, borderColor:'#334155'},
  pillTxt: {fontSize:13, fontWeight:'800', color:'#94a3b8'},
  schedBtn: {borderRadius:14, padding:14, alignItems:'center', marginBottom:8},
  schedBtnTxt: {color:'#fff', fontWeight:'900', fontSize:15},
  hint: {fontSize:11, color:'#475569', textAlign:'center', marginTop:8},
  historyRow: {backgroundColor:'#1e293b', borderRadius:12, padding:12, marginBottom:8, flexDirection:'row', alignItems:'flex-start', gap:10, borderWidth:1, borderColor:'#334155'},
  historyDot: {width:10, height:10, borderRadius:5, marginTop:6},
  historyMain: {fontSize:13, color:'#f1f5f9', fontWeight:'600', lineHeight:20},
  historyStatus: {fontSize:11, marginTop:2, fontWeight:'600'},
  historyActions: {flexDirection:'row', gap:8, marginTop:10, flexWrap:'wrap'},
  historyBtn: {borderRadius:8, paddingHorizontal:12, paddingVertical:7},
  historyBtnTxt: {color:'#fff', fontWeight:'700', fontSize:12},
  loadingOverlay: {...StyleSheet.absoluteFillObject, backgroundColor:'rgba(0,0,0,0.6)', justifyContent:'center', alignItems:'center'},
});
