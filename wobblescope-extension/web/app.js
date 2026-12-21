'use strict';
const $=id=>document.getElementById(id);
const tracePatterns=[[],[11,4],[2,4],[10,4,2,4],[6,4],[12,4,2,4,2,4],[1,3],[12,4,5,4]];
function sensorIndex(id){
    const number=/^S(\d+)$/.exec(id)?.[1];
    return number?Math.max(0,Number(number)-1):Math.max(0,session?.sensors.findIndex(s=>s.id===id)||0);
}
function tracePattern(id){return id==='toolhead'?[]:tracePatterns[sensorIndex(id)%tracePatterns.length];}
function traceStyle(ctx,id,reference){
    ctx.strokeStyle=id==='after-shaper'?'#1263a4':reference?'#757575':'#191919';
    ctx.lineWidth=reference?3.8:1.8;
    ctx.setLineDash(tracePattern(id));
}
function muxName(id,port){
    const internal=/^S(0[1-8])$/.exec(id);
    const physical=port??(internal?Number(internal[1])-1:null);
    return physical==null?id:String(physical).padStart(2,'0');
}
function sensorLabel(sensor){
    const port=session?.metadata?.mux_ports?.[sensor.id]??sensor.mux_channel;
    return muxName(sensor.id,port)+' · '+sensor.location_id;
}
function traceLegend(){
    const visible=spectrumView().series;
    $('legend').replaceChildren(...session.sensors.filter(sensor=>visible.some(([id])=>id===sensor.id)).map(sensor=>{
        const item=document.createElement('span');
        const key=document.createElement('canvas');
        key.width=44;key.height=12;key.setAttribute('aria-hidden','true');
        const ctx=key.getContext('2d');
        traceStyle(ctx,sensor.id,false);
        ctx.beginPath();ctx.moveTo(1,6);ctx.lineTo(43,6);ctx.stroke();
        item.append(key,sensorLabel(sensor));
        return item;
    }));
}
function sensorMarker(ctx,[x,y],id,estimated){
    ctx.beginPath();
    const vertices=[null,[[4,4],[-4,4],[-4,-4],[4,-4]],[[0,-5],[5,4],[-5,4]],
        [[0,-5],[5,0],[0,5],[-5,0]]][sensorIndex(id)%4];
    if(vertices){
        vertices.forEach(([dx,dy],i)=>i?ctx.lineTo(x+dx,y+dy):ctx.moveTo(x+dx,y+dy));
        ctx.closePath();
    }else ctx.arc(x,y,4.5,0,2*Math.PI);
    ctx.fillStyle=estimated?'#ffffff':'#222222';
    ctx.strokeStyle='#222222';ctx.lineWidth=1.25;
    ctx.fill();ctx.stroke();
}
let monitorSpectra={},monitorHistory=[],monitorViewedState=null;
let workflow='tests',monitorActive=false,monitorPolling=false,lastMonitorSession=null;
let activePrinter=null,printerProfiles=[],editingPrinter=null;
let sweepResponse=null,comparisonSweep=null,shapeEstimate=null,shaperFrameSpectra=null,frameMotion=null,comparisonFrameMotion=null;
let profile=null,recordingId=null,setupState=null,installPlan=null,piState=null,installedAxes={};
let session=null,result=null,baseline=null,baselineRecordingId=null,baselineWindow=null,baseResult=null,playing=true,phase=0,yaw=-.65,pitch=.38,geometry=null,requestNumber=0,printer=null;
let archivedSpectra=null,toolheadSpectra=null,hoverFrequency=null,hoverPlot=null;
const locations=['U-FL','U-FR','U-RR','B-FL','B-FR','B-RR','M-FL','M-RR'];
const points=[[-1,-1,1],[1,-1,1],[1,1,1],[-1,-1,0],[1,-1,0],[1,1,0],[-1,-1,.5],[1,1,.5]];
const edges=[['U-FL','U-FR'],['U-FR','U-RR'],['B-FL','B-FR'],['B-FR','B-RR'],['B-FR','U-FR'],['B-FL','M-FL'],['M-FL','U-FL'],['B-RR','M-RR'],['M-RR','U-RR'],['U-RR','U-RL'],['U-RL','U-FL'],['B-FR','M-FR'],['M-FR','U-FR']];
async function api(path,body){let r=await fetch('/api/'+path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});let v=await r.json();if(!r.ok)throw Error(v.error||r.statusText);return v;}
async function openRecording(id){
    message('Opening saved recording…');
    await load(await api('recording-preview/'+id),id);
}
async function fullRecording(){
    if(!recordingId||session?.sensors?.every(sensor=>Array.isArray(sensor.samples)))return session;
    return api('raw/'+recordingId);
}
function message(text,error=false){$('message').textContent=text;$('message').className=error?'error':'';}
function handle(fn){return async()=>{try{await fn();}catch(e){message(e.message,true);}};}
function metadata(){if(!session)return;$('graphs').replaceChildren();for(let g of session.metadata?.orchestration?.graphs||[]){let a=document.createElement('a');a.textContent='Toolhead '+g.axis.toUpperCase()+' graph'+(g.error?': unavailable':' (check freshness)');if(g.url&&/^\/api\/graphs\/[a-f0-9]{32}-[xy]\.png$/.test(g.url)){a.href=g.url;a.target='_blank';a.rel='noreferrer';}a.style.marginRight='16px';$('graphs').append(a);}$('metadata').textContent=JSON.stringify(boundedMetadata(session),null,2);}
function boundedMetadata(value,key='',depth=0){if(depth>9)return '[nested detail: download raw JSON]';if(Array.isArray(value)){if(key==='samples'||key==='raw_counts'||value.length>32)return {count:value.length,preview:value.slice(0,2).map(v=>boundedMetadata(v,'',depth+1)),detail:'Full data in recording files'};return value.map(v=>boundedMetadata(v,'',depth+1));}if(value&&typeof value==='object')return Object.fromEntries(Object.entries(value).map(([k,v])=>[k,boundedMetadata(v,k,depth+1)]));return value;}
function defaultSensors(){return profile?.sensors||locations.map((loc,i)=>({id:'S'+String(i+1).padStart(2,'0'),location_id:loc}));}
function withLayout(s){let next=structuredClone(s);next.metadata=next.metadata||{};if(!next.metadata.printer_id&&activePrinter){next.metadata.printer_id=activePrinter.id;next.metadata.printer_profile=structuredClone(activePrinter);}for(let sensor of next.sensors){let selected=next.metadata?.analysis_layout?.layout||next.metadata?.printer_profile?.layout||profile;let preset=selected?.sensors.find(p=>p.id===sensor.id);if(sensor.position_mm==null&&preset?.position_mm){sensor.location_id=preset.location_id;sensor.position_mm=[...preset.position_mm];sensor.coordinate_source=preset.coordinate_source||selected.coordinate_source||'user_entered';sensor.coordinate_frame=selected.coordinate_frame;}}return next;}
function layout(){let body=$('layoutRows');body.replaceChildren();(session?.sensors||defaultSensors()).forEach(s=>{let tr=document.createElement('tr');let id=document.createElement('td');let port=muxName(s.id,session?.metadata?.mux_ports?.[s.id]??s.mux_channel);id.textContent=port;tr.append(id);let loc=document.createElement('td'),input=document.createElement('input');input.value=s.location_id||port;input.setAttribute('aria-label',port+' location');loc.append(input);tr.append(loc);for(let j=0;j<3;j++){let td=document.createElement('td'),n=document.createElement('input');n.type='number';n.step='any';n.value=s.position_mm?.[j]??'';n.placeholder='unknown';n.setAttribute('aria-label',port+' '+['X','Y','Z'][j]+' mm');td.append(n);tr.append(td);}let q=document.createElement('td');const estimate=shapeEstimate?.sensors.find(item=>item.id===s.id);
    const mapped=installedAxes[s.id];
    const reference=mapped?.site===s.location_id?mapped.orientation:null;
    const applied=s.quality?.axes_verified&&s.orientation;
    const source=s.orientation_source==='fixed_mount'?' · fixed mount':'';
    const referenceSource=mapped?.source==='fixed_mount'?
        (session?' · current mount reference':' · fixed mount'):' · photos + gravity';
    q.textContent=applied?orientationLabel(applied)+source:estimate?orientationLabel(estimate.local_to_printer):
        reference?orientationLabel(reference)+referenceSource:'No axis map recorded';
    if(estimate){const note=document.createElement('small');note.className='fine';note.style.display='block';
        note.textContent='Photo + gravity estimate · '+estimate.position_basis+
            (s.position_mm==null?' · XYZ '+estimate.position_mm.map(v=>Number(v.toFixed(1))).join(', ')+' mm':'');
        q.append(note);}
tr.append(q);tr.dataset.id=s.id;body.append(tr);});}
async function load(s,id=null){recordingId=id;$('recordingFiles').replaceChildren();$('filesSummary').textContent=id?'Files saved locally.':'Save or download this recording to retain its files.';await profileReady;s=withLayout(s);session=s;geometry=null;result=null;sweepResponse=null;shapeEstimate=null;
const artifacts=id?await Promise.all(['sweep-response.json','provisional-56hz-shape.json','frame-shaper-spectra.json','frame-motion.json','spectra.json','toolhead-psd.json'].map(name=>
    api('artifacts/'+id+'/'+name).catch(()=>null))):[];
if(session!==s)return;
const [response,shapeReport,frameShaperReport,motionReport,storedSpectra,storedToolhead]=artifacts;
archivedSpectra=storedSpectra?.sensors||null;
toolheadSpectra=storedToolhead;
sweepResponse=response;
shaperFrameSpectra=frameShaperReport;
frameMotion=motionReport?.x?.total||motionReport?.y?.total?motionReport:null;
$('frameMotionMode').value='total';
shapeEstimate=recordingEstimate(shapeReport,s);
$('shapeView').options[1].disabled=!shapeEstimate;
$('shapeView').options[0].textContent=frameMotion?'Saved sweep shape':'Recording analysis';
$('shapeView').value=shapeEstimate?'estimate':'recording';
$('frequency').disabled=!!shapeEstimate;
$('rigid').disabled=!!shapeEstimate;
$('rigidLabel').textContent=frameMotion?'Subtract fitted rigid-body motion':'Subtract lower-reference rigid motion';
hoverFrequency=null;hoverPlot=null;
if(shapeEstimate)$('frequency').value=String(shapeEstimate.frequency);

$('plotMetric').options[0].disabled=!(response||frameMotion||shaperFrameSpectra);
$('plotMetric').value='psd';
const savedAxes=new Set([...nativeGraphs(s).map(graph=>graph.axis.toLowerCase()),...Object.keys(response?.axisResponses||{}),
    ...Object.keys(frameMotion||{}),...Object.keys(shaperFrameSpectra||{})]);
$('sweepAxis').replaceChildren(...[...savedAxes].sort().map(axis=>new Option(axis.toUpperCase(),axis)));
$('sweepAxisControl').hidden=!$('sweepAxis').options.length;
if(savedAxes.has('y'))$('sweepAxis').value='y';
playing=true;
$('animate').textContent='Pause';
$('plotBand').value=selectedSweep(response)?.bandHz?.[1]<=100?'5–100':'auto';
$('plotSensor').replaceChildren(new Option('All sensors',''));
for(let sensor of s.sensors)$('plotSensor').add(new Option(sensorLabel(sensor),sensor.id));
showNativeShapers(s);
$('windowStart').value='';$('windowEnd').value='';$('rigid').checked=false;$('sessionName').textContent=s.metadata?.conditions?.intervention||s.metadata?.recording_title||s.session_id||'Imported session';$('source').textContent=s.source==='synthetic'?'DEMO DATA':'PI RECORDING';$('sensorCount').textContent=s.sensors.length+' sensors';$('rate').textContent=(s.sample_rate_hz||'See metadata')+' Hz nominal';metadata();layout();
try{
    if(id&&(response||frameMotion||shaperFrameSpectra||archivedSpectra)){
        $('qualification').textContent='Saved recording';
        const timing=s.metadata?.orchestration?.frame_timing;
        $('qualificationDetail').textContent=timing?.source==='pi_monotonic'?
            'Frame response timed on the Pi':'Review individual graphs and recording details';
        $('shapeBadge').textContent=frameMotion?'Saved shape':'No saved shape';
        $('shapeReason').textContent=frameMotion?'Select an excitation frequency.':'Use Analyze window to calculate a shape from raw data.';
        refreshShapeEstimate();
        plot();
        traceLegend();
        message(s.metadata?.orchestration?.collection_complete===false?'Saved recording opened. Some sweep results are incomplete.':'Saved recording opened.');
    }else await analyze();
}finally{if(id)await showFiles(id);}}
function nativeGraphs(recording){
    return (recording?.metadata?.orchestration?.graphs||[])
        .filter(item=>!item.error&&/^\/api\/graphs\/[a-f0-9]{32}-[xy]\.png$/.test(item.url));
}
function showNativeShapers(recording){
    $('nativeShaperFigures').replaceChildren();
    for(const graph of nativeGraphs(recording)){
        const axis=graph.axis.toUpperCase();
        const panel=document.createElement('div');
        panel.className='klipper-figure';
        panel.dataset.axis=graph.axis.toLowerCase();
        const heading=document.createElement('h3');
        const label=recording.metadata?.conditions?.intervention;
        heading.textContent='Toolhead · Klipper '+axis+(label?' · '+label:'');
        const link=document.createElement('a'), image=document.createElement('img');
        link.href=graph.url;
        link.target='_blank';
        link.rel='noreferrer';
        if(graph.display_url){
            image.onerror=()=>{image.onerror=null;image.src=graph.url;};
            image.src=graph.display_url;
        }else image.src=graph.url;
        image.alt='Klipper '+axis+' toolhead PSD, candidate shapers and recommendation';
        link.append(image);
        panel.append(heading,link);
        $('nativeShaperFigures').append(panel);
    }
}
function displayKlipperPlot(axis,show){
    let visible=null;
    for(const panel of $('nativeShaperFigures').children){
        panel.hidden=!show||panel.dataset.axis!==axis;
        if(!panel.hidden)visible=panel;
    }
    $('nativeShaperGraph').hidden=!visible;
    return visible;
}
function analysisBody(s){let start=$('windowStart').value,end=$('windowEnd').value;const id=s===session?recordingId:baselineRecordingId;
    const input=id&&!s.sensors.every(sensor=>Array.isArray(sensor.samples))?{recording_id:id}:{session:s};
    return{...input,frequency_hz:Number($('frequency').value),axis:Number($('axis').value),remove_rigid:$('rigid').checked,
        geometry:s===session?geometry:null,window:start!==''&&end!==''?[Number(start),Number(end)]:null};}
async function analyze(){if(!session)return;result=null;$('qualification').textContent='Analysis unavailable';$('qualificationDetail').textContent='No current result';$('shapeBadge').textContent='NO CURRENT RESULT';$('shapeReason').textContent='No current result. Check analysis inputs if an error appears above.';plot();let n=++requestNumber;let v=await api('analyze',analysisBody(session));if(n!==requestNumber)return;result=v;$('qualification').textContent=v.phase_allowed?(session.source==='synthetic'?'Demo timing':'Phase checks passed'):'Phase view withheld';$('qualificationDetail').textContent=v.phase_allowed?'Timing and sensor orientations verified':v.blocked_reasons[0];$('geometryStatus').textContent=session.sensors.some(s=>s.coordinate_source==='cad_nominal')?'CAD nominal':v.geometry_supplied?'Custom coordinates':'No coordinates';$('geomLabel').textContent=(session.sensors.some(s=>s.coordinate_source==='cad_nominal')?'CAD layout':v.geometry_supplied?'Sensor layout':'Schematic spacing')+' · motion exaggerated';$('shapeBadge').textContent=session.source==='synthetic'?'SYNTHETIC DEMO':v.phase_allowed?'QUALIFIED BAND':'UNQUALIFIED';$('shapeBadge').className='badge'+(session.source==='synthetic'?' demo':'');$('shapeReason').textContent=v.phase_allowed?`${v.frequency_hz} Hz · ${v.window_s[0].toFixed(2)}–${v.window_s[1].toFixed(2)} s · common phase reference; one global visual scale.`:v.blocked_reasons[0]+(v.blocked_reasons.length>1?' · See signal quality details.':'');$('qualityDetails').hidden=!v.blocked_reasons.length;$('qualityReasons').replaceChildren();v.blocked_reasons.forEach(reason=>{let li=document.createElement('li');li.textContent=reason;$('qualityReasons').append(li);});
refreshShapeEstimate();
traceLegend();if(baseline){baseResult=await api('analyze',{...analysisBody(baseline),remove_rigid:false,window:baselineWindow});}plot();let o=session.metadata?.orchestration;if(o&&(o.command_error||!o.full_excitation_coverage_verified||o.collection_complete===false))message('Incomplete recording: check excitation coverage and toolhead data in recording details. Available data has been saved.',true);else if(session.metadata?.print_monitor?.valid_print_interval===false)message('This window includes a print-state change. Data is available for diagnosis and excluded from the printing-only PSD history.',true);else if(session.metadata?.print_monitor?.collection_complete===false)message('Incomplete monitoring window. Available raw data has been saved.',true);else if(session.metadata?.export_error)message('Raw recording saved. Some export files could not be created.',true);else message(session.source==='synthetic'?'Demo data — generated signals, not a printer recording.':'Recording loaded. Select a frequency or time interval to inspect the response.');}
function recordingEstimate(report, recording){
    const digest=recording.metadata?.raw_source?.sha256;
    if(!digest||!Number.isFinite(report?.frequency_hz))return null;
    const match=report.runs?.find(run=>run.sha256===digest);
    if(!match||match.sensors?.length!==recording.sensors.length)return null;
    const vector=value=>Array.isArray(value)&&value.length===3&&value.every(Number.isFinite);
    for(const row of match.sensors){
        if(!recording.sensors.some(s=>s.id===row.id&&s.location_id===row.site)||
           !vector(row.position_mm)||!vector(row.displacement_peak_um_real)||!vector(row.displacement_peak_um_imag)||
           !Array.isArray(row.local_to_printer)||row.local_to_printer.length!==3||!row.local_to_printer.every(vector))return null;
    }
    if(new Set(match.sensors.map(row=>row.id)).size!==recording.sensors.length)return null;
    const maximum=Math.max(...match.sensors.flatMap(row=>row.displacement_peak_um_real.map(
        (value,i)=>Math.hypot(value,row.displacement_peak_um_imag[i]))));
    if(!(maximum>0))return null;
    const shape=match.sensors.map(row=>({id:row.id,location_id:row.site,position:row.position_mm,
        phase_resolved:true,estimated:true,
        normalized_real:row.displacement_peak_um_real.map(value=>value/maximum),
        normalized_imag:row.displacement_peak_um_imag.map(value=>value/maximum)}));
    return {frequency:report.frequency_hz,sensors:match.sensors,shape};
}
function orientationLabel(matrix){
    return ['X','Y','Z'].map((axis,col)=>{
        const row=matrix.findIndex(values=>Math.abs(values[col])>.5);
        if(row<0)return axis+' → ?';
        return axis+' → '+(matrix[row][col]>0?'+':'−')+'XYZ'[row];
    }).join(' · ');
}
function activeShapeEstimate(){return $('shapeView').value==='estimate'?shapeEstimate:null;}
function activeFrameMotion(){return frameMotion?.[$('sweepAxis').value]?.[$('frameMotionMode').value];}
function savedSweepShape(){
    const shapes=activeFrameMotion()?.shapes;
    const requested=Number($('frequency').value);
    if(!shapes||!Number.isFinite(requested))return null;
    const frequencies=Object.keys(shapes).map(Number);
    if(!frequencies.length)return null;
    const nearest=frequencies.reduce((a,b)=>Math.abs(a-requested)<=Math.abs(b-requested)?a:b);
    return Math.abs(nearest-requested)<=2?{frequency:nearest,nodes:shapes[nearest].nodes}:null;
}
function refreshShapeEstimate(){
    const estimate=activeShapeEstimate();
    $('frequency').disabled=!!estimate;
    $('rigid').disabled=!!estimate;
    $('qualification').previousElementSibling.textContent=estimate?'PHASE REFERENCE':'PHASE QUALITY';
    if(!estimate)return;
    $('shapeBadge').textContent='Y · '+estimate.frequency+' Hz';
    $('shapeBadge').className='badge';
    $('qualification').textContent='07 · front-right top';
    $('qualificationDetail').textContent='All sensor motion is relative to this reference';
    $('shapeReason').textContent='Animated frame response during the Y sweep.';
    $('geomLabel').textContent='K1 Max sensor layout · motion magnified';
}
$('shapeView').onchange=handle(async()=>{
    if(activeShapeEstimate()){
        $('frequency').value=String(shapeEstimate.frequency);
        $('rigid').checked=false;
        phase=0;
    }
    await analyze();
});
function canvas(id){let c=$(id),dpr=devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;if(c.width!==Math.round(w*dpr)||c.height!==Math.round(h*dpr)){c.width=Math.round(w*dpr);c.height=Math.round(h*dpr);}let ctx=c.getContext('2d');ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);return{c,ctx,w,h};}
function selectedSweep(report){
    return report?.axisResponses?report.axisResponses[$('sweepAxis').value]:report;
}
const rmsCache=new WeakMap();
function spectralRms(trace){
    if(rmsCache.has(trace))return rmsCache.get(trace);
    const f=trace.frequency_hz, p=trace.psd;
    const result={frequency_hz:[],values:[]};
    if(!f?.length||!p?.length)return result;
    const integral=[0];
    for(let i=1;i<f.length;i++)integral.push(integral[i-1]+(p[i]+p[i-1])*(f[i]-f[i-1])/2);
    function powerBelow(target){
        let low=0,high=f.length-1;
        while(high-low>1){
            const mid=Math.floor((low+high)/2);
            if(f[mid]<=target)low=mid;else high=mid;
        }
        const width=target-f[low];
        const end=p[low]+(p[high]-p[low])*width/(f[high]-f[low]);
        return integral[low]+width*(p[low]+end)/2;
    }
    for(let center=Math.ceil(f[0]+1);center<=Math.floor(f.at(-1)-1);center++){
        result.frequency_hz.push(center);
        result.values.push(Math.sqrt(Math.max(0,powerBelow(center+1)-powerBelow(center-1))));
    }
    rmsCache.set(trace,result);
    return result;
}
function spectrumView() {
    const selected=selectedSweep(sweepResponse), referenceSweep=selectedSweep(comparisonSweep);
    const response=$('plotMetric').value==='response';
    const makeSweep=report=>Object.fromEntries((report?.response||[]).filter(sensor=>sensor.timedAmplitudeUsable)
        .map(sensor=>[sensor.sensor,{frequency_hz:sensor.bins.map(bin=>bin.freq),values:sensor.bins.map(bin=>bin.rms)}]));
    const makePsd=spectra=>Object.fromEntries(Object.entries(spectra||{}).map(([id,series])=>
        [id,{frequency_hz:series.frequency_hz,values:series.psd}]));
    const motion=activeFrameMotion();
    const source=motion||($('frameMotionMode').value==='total'?selected:null);
    const sweepAxis=$('sweepAxis').value;
    const head=toolheadSpectra?.[sweepAxis];
    const pairedRms=response&&!!head;
    const axis='XYZ'[Number($('axis').value)]||'X';
    const cached=Object.fromEntries(Object.entries(archivedSpectra||{}).flatMap(([id,sensor])=>
        sensor.axes?.[axis]?.psd?.length?[[id,sensor.axes[axis]]]:[]));
    const sensorSpectra=motion?.spectra ||
        ($('frameMotionMode').value==='total'?shaperFrameSpectra?.[sweepAxis]?.spectra||result?.spectra||cached:null);
    const asRms=spectra=>Object.fromEntries(Object.entries(spectra||{}).map(([id,trace])=>[id,spectralRms(trace)]));
    const current=response?(pairedRms?asRms(sensorSpectra):makeSweep(source)):makePsd(sensorSpectra);
    const referenceMotion=comparisonFrameMotion?.[$('sweepAxis').value]?.[$('frameMotionMode').value];
    const reference=response?(pairedRms?asRms(referenceMotion?.spectra):
        makeSweep(referenceMotion||($('frameMotionMode').value==='total'?referenceSweep:null)))
        :makePsd(referenceMotion?.spectra||($('frameMotionMode').value==='total'?baseResult?.spectra:null));
    const sensor=$('plotSensor').value;
    const visible=(set)=>Object.entries(set).filter(([id])=>!sensor||id===sensor);
    const series=[...visible(reference).map(item=>[...item,true]),...visible(current).map(item=>[...item,false])];
    const toolhead=pairedRms?[['toolhead',spectralRms(head),false]]:response?[referenceSweep?.toolhead,selected?.toolhead].flatMap((trace,i)=>
        trace?.bins.length?[['toolhead',{frequency_hz:trace.bins.map(bin=>bin.freq),values:trace.bins.map(bin=>bin.rms)},i===0]]:[]):[];
    const candidates=head?.shapers||[];
    const best=candidates.find(shaper=>shaper.name===head?.recommended);
    const toolheadPsd=!response&&head?[['toolhead',{frequency_hz:head.frequency_hz,values:head.psd},false]]:[];
    if(toolheadPsd.length&&best){
        toolheadPsd.push(['after-shaper',{frequency_hz:head.frequency_hz,values:head.psd.map((power,i)=>power*best.ratio[i])},false]);
    }
    const native=!response&&nativeGraphs(session).some(item=>item.axis.toLowerCase()===$('sweepAxis').value);
    let band=native&&!head?'0–200':$('plotBand').value;
    if(band==='auto'&&!response&&head)band='0–200';
    if(band==='auto'&&pairedRms&&selected?.bandHz){
        band=selected.bandHz.join('–');
    }else if(band==='auto'){
        const end=pairedRms?selected?.bandHz?.[1]||150:Math.max(...[...series,...toolhead].map(([,entry])=>entry.frequency_hz.at(-1)||0),0);
        band=(response?(selected?.bandHz?.[0]||5):1)+'–'+Math.max(5,end?Math.ceil(end/5)*5:150);
    }
    const shapers=!response&&head?candidates.map(shaper=>({...shaper,frequency_hz:head.frequency_hz})):[];
    return {response,series,toolhead,toolheadPsd,shapers,best,pairedRms,band:band.split('–').map(Number)};
}
function chartBounds(w,h,sharedScale=false){return {left:47,right:w-(sharedScale?44:15),top:30,bottom:h-35};}
function drawSpectrum(id,{response,series,band:[from,to],linearPsd=false,showCursor=true,sharedScale=false,shapers=[]}){
    const {ctx,w,h}=canvas(id);
    const {left,right,top,bottom}=chartBounds(w,h,sharedScale);
    const values=[];
    for(const [,entry] of series){
        entry.frequency_hz.forEach((f,i)=>{if(f>=from&&f<=to&&entry.values[i]>0)values.push(entry.values[i]);});
    }
    const maximum=values.reduce((a,v)=>Math.max(a,v),0);
    const stepRaw=maximum/4||0.5;
    const decade=10**Math.floor(Math.log10(stepRaw));
    const step=([1,2,2.5,5,10].find(n=>n>=stepRaw/decade)||10)*decade;
    const linearTop=Math.max(step,Math.ceil(maximum/step)*step);
    const logHigh=maximum?Math.ceil(Math.log10(maximum)):0;
    const minimum=values.reduce((a,v)=>Math.min(a,v),Infinity);
    const logLow=Math.min(logHigh-1,Math.max(logHigh-5,minimum===Infinity?-5:Math.floor(Math.log10(minimum))));
    const x=f=>left+(right-left)*(f-from)/(to-from);
    const y=v=>response||linearPsd?bottom-(bottom-top)*v/linearTop:
        bottom-(bottom-top)*(Math.log10(Math.max(v,10**logLow))-logLow)/(logHigh-logLow);
    ctx.font='11px system-ui';
    ctx.fillStyle='#454545';
    ctx.strokeStyle='#dedede';
    const recordedEnd=Math.max(0,...series.map(([,entry])=>entry.frequency_hz.at(-1)||0));
    if(response&&recordedEnd&&to>recordedEnd){
        ctx.fillStyle='#eeeeee';ctx.fillRect(x(Math.max(recordedEnd,from)),top,x(to)-x(Math.max(recordedEnd,from)),bottom-top);
        ctx.fillStyle='#454545';
    }
    const horizontal=(value,label)=>{
        ctx.beginPath();ctx.moveTo(left,y(value));ctx.lineTo(right,y(value));ctx.stroke();ctx.fillText(label,2,y(value)+3);
    };
    if(response||linearPsd){for(let i=0;i<=Math.round(linearTop/step);i++)horizontal(i*step,String(Number((i*step).toPrecision(4))));}
    else{for(let e=logLow;e<=logHigh;e++)horizontal(10**e,'10^'+e);}
    const tick=to-from<=25?5:to-from<=75?10:25;
    const ticks=new Set([from,to]);
    for(let f=Math.ceil(from/tick)*tick;f<=to;f+=tick)if(f-from>=tick/2&&to-f>=tick/2)ticks.add(f);
    for(const f of ticks){
        ctx.beginPath();ctx.moveTo(x(f),top);ctx.lineTo(x(f),bottom);ctx.stroke();
        ctx.fillText(String(f),x(f)-7,bottom+17);
    }
    ctx.save();ctx.beginPath();ctx.rect(left,top,right-left,bottom-top);ctx.clip();
    for(const [sensorId,entry,reference] of [...series].sort((a,b)=>Number(b[2])-Number(a[2]))){
        traceStyle(ctx,sensorId,reference);
        ctx.beginPath();
        let connected=false;
        entry.frequency_hz.forEach((f,i)=>{
            const value=entry.values[i];
            if(!Number.isFinite(value)){connected=false;return;}
            const px=x(f),py=y(value);
            if(connected)ctx.lineTo(px,py);else ctx.moveTo(px,py);
            connected=true;
        });
        ctx.stroke();
    }
    for(const [index,shaper] of shapers.entries()){
        ctx.strokeStyle='#6e6e6e';
        ctx.lineWidth=1.1;
        ctx.setLineDash(tracePatterns[index+1]);
        ctx.beginPath();
        shaper.frequency_hz.forEach((f,i)=>{
            const ordinate=bottom-(bottom-top)*shaper.ratio[i];
            if(i===0)ctx.moveTo(x(f),ordinate);else ctx.lineTo(x(f),ordinate);
        });
        ctx.stroke();
    }
    ctx.globalAlpha=1;ctx.setLineDash([3,3]);ctx.strokeStyle='#565656';
    if(showCursor){
        const cursor=x(hoverFrequency??Number($('frequency').value));
        ctx.beginPath();ctx.moveTo(cursor,top);ctx.lineTo(cursor,bottom);ctx.stroke();
    }
    ctx.restore();
    ctx.fillStyle='#454545';
    if(shapers.length){
        ctx.fillText('Shaper response',Math.max(left,right-95),15);
        for(const ratio of [0,.25,.5,.75,1])ctx.fillText(String(ratio),right+3,bottom-(bottom-top)*ratio+3);
    }
    ctx.fillText(response?(id==='toolheadSweep'?'Toolhead acceleration, m/s² RMS':'Frame acceleration, m/s² RMS'):'PSD, (m/s²)²/Hz',left,15);
    ctx.fillText('Frequency, Hz',Math.max(left,right-80),h-3);
    if(!maximum)ctx.fillText(session?'No data in this frequency band':'Load a recording to view the response',left+10,top+32);
}
function plot(){
    const view=spectrumView();
    const activeAxis=$('sweepAxis').value;
    const redraw=view.toolheadPsd.length>0;
    const native=displayKlipperPlot(activeAxis,!view.response&&!redraw);
    $('toolheadPsdPanel').hidden=!redraw;
    $('plotBand').disabled=!!native;
    $('framePlotTitle').textContent='Frame sensors · '+(view.response?'RMS':'PSD')+
        (activeAxis?' · '+activeAxis.toUpperCase():'')+($('rigid').checked&&frameMotion?' · rigid motion removed':'');
    drawSpectrum('spectra',{...view,linearPsd:!!native||redraw,sharedScale:redraw,shapers:[]});
    if(redraw){
        drawSpectrum('toolheadPSD',{...view,series:view.toolheadPsd,linearPsd:true,sharedScale:true});
        drawShaperLegend(view,activeAxis);
    }
    const hasToolhead=nativeGraphs(session).some(item=>item.axis.toLowerCase()===activeAxis);
    $('toolheadPanel').hidden=!view.response||!hasToolhead&&!view.toolhead.length;
    $('toolheadStatus').textContent=view.pairedRms?'Acceleration RMS in 2 Hz bands':
        view.toolhead.length?'':'No numeric toolhead RMS is saved for this run.';
    if(!$('toolheadPanel').hidden)drawSpectrum('toolheadSweep',{...view,series:view.toolhead,shapers:[]});
    paintFrequencyReadout(view);

    if(frameMotion){
        const shape=savedSweepShape();
        $('rigid').disabled=false;
        $('shapeBadge').textContent=shape?activeAxis.toUpperCase()+' sweep · '+shape.frequency+' Hz':'No shape at this frequency';
        $('qualification').textContent=shape?'Saved frame motion':'Choose a recorded frequency';
        $('qualificationDetail').textContent='Frame sensors timed on the Pi';
        $('qualityDetails').hidden=true;
        $('shapeReason').textContent=!shape?'Select a frequency on the frame plot.':$('frameMotionMode').value==='residual'
            ?'Frame motion after the four-front-corner rigid fit.'
            :'Total frame motion.';
    }
    const activeSweep=selectedSweep(sweepResponse);
    const frameEnd=Math.max(0,...(activeSweep?.response||[]).filter(row=>row.timedAmplitudeUsable)
        .map(row=>row.bins.at(-1)?.freq||0));
    const label=session?.metadata?.conditions?.intervention;
    const frameDescription=frameEnd?'Frame data through '+frameEnd+' Hz. ':'';
    const toolheadDescription=view.toolhead.length?'Frame and toolhead use acceleration RMS. Toolhead gaps mark missing samples. ':'';
    const gapDescription=activeSweep?.response?.some(row=>row.bins.some(bin=>bin.rms===null))
        ?'Gaps indicate invalid frame samples. ':'';
    $('plotCaption').textContent=view.pairedRms?'Both plots show acceleration RMS from the same 2 Hz frequency bands.':
        view.response
        ?(label?label+' · ':'')+frameDescription+toolheadDescription+gapDescription+(sweepResponse?.timingNote?' '+sweepResponse.timingNote:'')+(baseline?' The pinned run uses thicker gray lines.':'')
        :(native||redraw?'Both PSD plots use the same frequency scale.':'Log-scale acceleration PSD.')+
        (label?' '+label+'.':'')+(baseline?' The pinned run uses thicker gray lines.':'');
}
function drawShaperLegend(view,axis){
    const key=JSON.stringify([recordingId,axis,view.best?.name,view.shapers.map(shaper=>shaper.name)]);
    if($('shaperLegend').dataset.key===key)return;
    $('shaperLegend').dataset.key=key;
    const labels=[];
    function add(label,color,dash=[]){
        const item=document.createElement('span');
        const swatch=document.createElement('canvas');
        swatch.width=32;swatch.height=10;
        const ctx=swatch.getContext('2d');
        ctx.strokeStyle=color;ctx.setLineDash(dash);
        ctx.beginPath();ctx.moveTo(0,5);ctx.lineTo(32,5);ctx.stroke();
        item.append(swatch,label);labels.push(item);
    }
    add('Measured','#191919');
    if(view.best)add('After '+view.best.name.toUpperCase(),'#1263a4');
    view.shapers.forEach((shaper,i)=>add(shaper.name.toUpperCase()+' '+shaper.tuning_hz.toFixed(1)+' Hz','#6e6e6e',tracePatterns[i+1]));
    $('shaperLegend').replaceChildren(...labels);
    const note=$('shaperNote');
    note.textContent=view.best?'Klipper recommends '+view.best.name.toUpperCase()+' at '+view.best.tuning_hz.toFixed(1)+' Hz. ':'';
    const native=nativeGraphs(session).find(graph=>graph.axis.toLowerCase()===axis);
    if(native){
        const link=document.createElement('a');
        link.href=native.url;link.target='_blank';link.rel='noreferrer';
        link.textContent='Original Klipper result';
        note.append(link);
    }
}
function paintFrequencyReadout(view){
    const readout=$('frequencyReadout');
    readout.hidden=false;
    readout.style.visibility=hoverFrequency===null?'hidden':'visible';
    if(hoverFrequency===null)return;
    const traces=hoverPlot==='toolheadPSD'?view.toolheadPsd:hoverPlot==='toolheadSweep'?view.toolhead:view.series;
    const rows=[];
    for(const [id,trace,pinned] of traces){
        const frequencies=trace.frequency_hz;
        if(hoverFrequency<frequencies[0]||hoverFrequency>frequencies.at(-1))continue;
        const index=frequencies.reduce((best,f,i)=>Math.abs(f-hoverFrequency)<Math.abs(frequencies[best]-hoverFrequency)?i:best,0);
        const value=trace.values[index];
        if(Number.isFinite(value))rows.push((id==='toolhead'?'Toolhead':id==='after-shaper'?'After shaper':muxName(id))+
            (pinned?' (pinned)':'')+' '+Number(value.toPrecision(3)));
    }
    readout.textContent=hoverFrequency.toFixed(1)+' Hz'+(rows.length?' · '+rows.join(' · ')+' '+(view.response?'m/s² RMS':'(m/s²)²/Hz'):'');
}
function nominalDisplayPosition(sensor,rows){
    const byLocation=location=>rows.find(row=>row.location_id===location)?.position_mm;
    if(sensor.location_id==='U-RL'){
        const rr=byLocation('U-RR'),fl=byLocation('U-FL'),fr=byLocation('U-FR');
        if(rr&&fl&&fr)return [fl[0]+fr[0]-rr[0],rr[1],rr[2]];
    }
    if(sensor.location_id==='M-FR'){
        const top=byLocation('U-FR'),bottom=byLocation('B-FR');
        if(top&&bottom)return top.map((value,i)=>(value+bottom[i])/2);
    }
    return null;
}
function drawShape(){const estimate=activeShapeEstimate();
    const scheduled=savedSweepShape()?.nodes;
    const animateMotion=!!estimate||!!scheduled||(!frameMotion&&result?.phase_allowed);
    let{ctx,w,h}=canvas('shape'),sh=estimate?.shape||scheduled||(!frameMotion&&result?.shape)||[],rows=session?.sensors||defaultSensors();const hasCoordinates=rows.some(row=>row.position_mm);
let base=rows.map(s=>{
    const found=sh.find(v=>v.id===s.id);
    const hint=!found?.position&&!s.position_mm&&hasCoordinates?nominalDisplayPosition(s,rows):null;
    const p=found?.position||s.position_mm||hint||(!hasCoordinates?points[locations.indexOf(s.location_id)]:null);
    return {id:s.id,loc:found?.location_id||s.location_id,p,v:found,estimated:!!hint||!!found?.estimated};
}).filter(r=>r.p);
if(!base.length){ctx.fillStyle='#484848';ctx.fillText('Enter sensor positions to place this layout',14,24);requestAnimationFrame(drawShape);return;}
const caption=base.some(r=>r.estimated)?'Drag to orbit · ≈ estimated position':'Drag to orbit · dashed outline = reference';
if($('layoutCaption').textContent!==caption)$('layoutCaption').textContent=caption;
let mins=[0,1,2].map(k=>Math.min(...base.map(r=>r.p[k]))),maxs=[0,1,2].map(k=>Math.max(...base.map(r=>r.p[k]))),scale=Math.max(...maxs.map((v,k)=>v-mins[k]),1);let project=p=>{let x=p[0]*Math.cos(yaw)-p[1]*Math.sin(yaw),y=p[0]*Math.sin(yaw)+p[1]*Math.cos(yaw),z=p[2]*Math.cos(pitch)-y*Math.sin(pitch);return[w/2+x*Math.min(w,h)*.58,h*.56-z*Math.min(w,h)*.58];};let norm=p=>p.map((v,k)=>(v-(maxs[k]+mins[k])/2)/scale);let original={},deformed={};base.forEach(r=>{let p=norm(r.p);original[r.loc]=project(p);let gain=Number($('gain').value),v=r.v;let q=p.map((x,k)=>x+(animateMotion&&v&&v.phase_resolved?gain*(v.normalized_real[k]*Math.cos(phase)-v.normalized_imag[k]*Math.sin(phase)):0));deformed[r.loc]=project(q);});function line(map,dash,color){ctx.strokeStyle=color;ctx.lineWidth=dash?1:2;ctx.setLineDash(dash?[5,5]:[]);edges.forEach(([a,b])=>{if(!map[a]||!map[b])return;ctx.beginPath();ctx.moveTo(...map[a]);ctx.lineTo(...map[b]);ctx.stroke();});}line(original,true,'#777777');line(deformed,false,'#222222');ctx.setLineDash([]);base.forEach(r=>{
    const p=deformed[r.loc],o=original[r.loc];
    ctx.strokeStyle='#3b3b3b';ctx.lineWidth=1.15;
    ctx.beginPath();ctx.moveTo(...o);ctx.lineTo(...p);ctx.stroke();
    sensorMarker(ctx,p,r.id,r.estimated);
    ctx.font='11px system-ui';ctx.fillStyle='#242424';
    ctx.fillText(sensorLabel(rows.find(sensor=>sensor.id===r.id))+(r.estimated?' ≈':'')+(r.v&&!r.v.phase_resolved?' (unresolved)':''),p[0]+9,p[1]-7);
});ctx.fillStyle='#484848';ctx.font='10px system-ui';ctx.fillText('X / Y horizontal · Z upright',14,h-16);if(session?.source==='synthetic'){ctx.fillStyle='#343434';ctx.fillText('SYNTHETIC · NOT PRINTER DATA',14,22);}if(playing&&animateMotion)phase+=.035;requestAnimationFrame(drawShape);}
let drag=null;$('shape').addEventListener('pointerdown',e=>{drag=[e.clientX,e.clientY];$('shape').setPointerCapture(e.pointerId);});$('shape').addEventListener('pointermove',e=>{if(!drag)return;yaw-=(e.clientX-drag[0])*.008;pitch=Math.max(-1.1,Math.min(1.1,pitch+(e.clientY-drag[1])*.008));drag=[e.clientX,e.clientY];});$('shape').addEventListener('pointerup',()=>drag=null);$('shape').addEventListener('pointercancel',()=>drag=null);
function frequencyAt(event){
    const rect=event.currentTarget.getBoundingClientRect();
    const view=spectrumView();
    const {left,right}=chartBounds(rect.width,rect.height,view.toolheadPsd.length>0);
    const [from,to]=view.band;
    const x=event.clientX-rect.left;
    return x<left||x>right?null:from+(x-left)/(right-left)*(to-from);
}
for(const id of ['spectra','toolheadPSD','toolheadSweep']){
    $(id).addEventListener('pointermove',event=>{
        hoverFrequency=frequencyAt(event);
        hoverPlot=id;
        plot();
    });
    $(id).addEventListener('pointerleave',()=>{hoverFrequency=null;hoverPlot=null;plot();});
    $(id).addEventListener('click',event=>{
        if(activeShapeEstimate())return;
        const value=frequencyAt(event);
        if(value===null)return;
        $('frequency').value=value.toFixed(1);
        if(frameMotion)plot();else handle(analyze)();
    });
}
for(const id of ['plotMetric','plotBand','plotSensor','sweepAxis'])$(id).onchange=()=>{
    hoverFrequency=null;hoverPlot=null;plot();if(session)traceLegend();
};
$('frequency').addEventListener('input',()=>{if(frameMotion)plot();});
$('demo').onclick=handle(async()=>load(await api('demo')));$('analyze').onclick=handle(analyze);$('frequency').onchange=handle(async()=>{if(frameMotion)plot();else await analyze();});$('axis').onchange=handle(async()=>{if(archivedSpectra){plot();traceLegend();}else await analyze();});
$('rigid').onchange=handle(async()=>{
    if(frameMotion){
        $('frameMotionMode').value=$('rigid').checked?'residual':'total';
        plot();traceLegend();
    }else await analyze();
});
$('animate').onclick=()=>{playing=!playing;$('animate').textContent=playing?'Pause':'Animate';};
$('import').onchange=handle(async()=>{let file=$('import').files[0];if(file)await load(JSON.parse(await file.text()));});
$('applyLayout').onclick=handle(async()=>{await profileReady;if(session?.metadata?.printer_id&&session.metadata.printer_id!==activePrinter.id)throw Error('Select the recording’s printer before changing its sensor layout.');let next=structuredClone(await fullRecording()),layoutNext=structuredClone(profile);for(let row of $('layoutRows').rows){let inputs=[...row.querySelectorAll('input')],s=(next?.sensors||layoutNext.sensors).find(s=>s.id===row.dataset.id);if(!s)continue;s.location_id=inputs[0].value.trim();let coords=inputs.slice(1).map(n=>n.value);if(coords.some(v=>v!=='')&&coords.some(v=>v===''))throw Error('Supply all three coordinates or leave all blank');let pos=coords.every(v=>v==='')?null:coords.map(Number);if(JSON.stringify(pos)!==JSON.stringify(s.position_mm))s.coordinate_source='user_entered';s.position_mm=pos;let preset=layoutNext.sensors.find(p=>p.id===s.id);if(preset)Object.assign(preset,{location_id:s.location_id,position_mm:s.position_mm,coordinate_source:s.coordinate_source||preset.coordinate_source});}let saved=await api('profiles/save',{id:activePrinter.id,revision:activePrinter.revision,layout:layoutNext});activePrinter=saved;profile=saved.layout;printerProfiles=printerProfiles.map(p=>p.id===saved.id?saved:p);if(next){next.metadata.analysis_layout={profile_id:saved.id,profile_revision:saved.revision,layout:structuredClone(saved.layout),applied_utc:new Date().toISOString()};await load(next);}else layout();message('Sensor layout saved for '+saved.name+'.');});
$('fixedMountLayout').onclick=handle(async()=>{
    const saved=await api('profiles/save',{id:activePrinter.id,revision:activePrinter.revision,layout_preset:'k1-max-r04-fixed'});
    printerProfiles=printerProfiles.map(item=>item.id===saved.id?saved:item);
    await selectPrinter(saved);
    message('Fixed-mount layout applied. Use the mux ports shown for each position.');
});
$('pin').onclick=handle(async()=>{if(!session)throw Error('Load a session first');baseline=structuredClone(session);baselineRecordingId=recordingId;baselineWindow=analysisBody(session).window;comparisonSweep=sweepResponse;comparisonFrameMotion=frameMotion;$('comparison').textContent=' '+(baseline.session_id||'Imported')+' · compare conditions in metadata';await analyze();});
async function showFiles(id){$('recordingFiles').replaceChildren();let raw=document.createElement('a');raw.href='/api/raw/'+id;raw.textContent='Raw session JSON';raw.setAttribute('download','recording.json');$('recordingFiles').append(raw);try{let manifest=await api('recordings/'+id+'/files');$('filesSummary').textContent=manifest.files.length+' files saved · raw data, plots and recording details';for(let file of [...manifest.files.filter(f=>f.name!=='session.json'),{name:'manifest.json'}]){let link=document.createElement('a');link.href='/api/artifacts/'+id+'/'+encodeURIComponent(file.name);link.textContent=file.name;link.setAttribute('download','');$('recordingFiles').append(link);}}catch(e){$('filesSummary').textContent='Raw recording saved. Other files need attention: '+e.message;}}
$('export').onclick=handle(async()=>{if(!session)throw Error('Load a recording first');if(!recordingId){let saved=await api('import',session);recordingId=saved.session_id;await list();await showFiles(recordingId);}let link=document.createElement('a');link.href='/api/bundles/'+recordingId;link.setAttribute('download','Shake-n-Bake-recording.zip');link.click();});
async function list(){
    const printerId=encodeURIComponent(activePrinter?.id||'k1-max');
    const [sessions, monitors]=await Promise.all([api('sessions?printer_id='+printerId),api('monitors?printer_id='+printerId)]);
    const savedMonitors=new Set(monitors.map(monitor=>monitor.monitor_id));
    const rows=sessions.filter(recording=>!savedMonitors.has(recording.monitor_id));
    evidenceOptions(sessions);
    $('sessionList').replaceChildren();
    if(!rows.length)$('sessionList').textContent='No test batches saved. Print batches are under Print monitoring.';
    for(const row of rows){
        const button=document.createElement('button');
        button.textContent=new Date(row.modified*1000).toLocaleString()+' · '+(row.source==='synthetic'?'Demo · ':'')+recordingLabel(row);
        button.onclick=handle(()=>openRecording(row.id));
        $('sessionList').append(button);
    }
}
$('save').onclick=handle(async()=>{if(!session)throw Error('Load a recording first');if(recordingId){message('Recording is already saved.');return;}let saved=await api('import',session);recordingId=saved.session_id;await list();await showFiles(recordingId);message('Recording and files saved locally.');});
function readiness(){
    const macro=$('recipe').value;
    const piIdle=piState?.state==='idle';
    const piConnected=piState?.source==='pi';
    const printerReady=printer?.info?.state==='ready';
    const macroReady=macro==='KLIPPER_SWEEP'?printerReady&&printer?.macros?.includes('TEST_RESONANCES_GRAPHS'):
        macro==='NATIVE_Y_5_100'?printerReady&&printer?.toolhead?.homed_axes==='xyz':
        macro.startsWith('SNB_')?setupState?.ready&&setupState.installed.includes(macro):printer?.macros?.includes(macro);
    const busy=monitorActive||serverBusy||polling;
    $('run').disabled=busy||!piIdle||!!macro&&!(piConnected&&setupState?.printer?.idle&&macroReady);
    $('startMonitor').disabled=busy||!piIdle||!piConnected||!printerReady;
    const connected=piConnected&&printerReady&&(workflow==='monitor'||!macro||macroReady);
    $('setupBadge').textContent=connected?'CONNECTED':!setupState?'NOT CONNECTED':
        !printerReady?'PRINTER UNAVAILABLE':!piConnected?'ACQUISITION OFFLINE':'TEST UNAVAILABLE';
    if(connected&&workflow==='tests'&&macro==='KLIPPER_SWEEP'&&setupState?.printer?.idle){
        $('connectionStatus').textContent=printer.toolhead?.homed_axes==='xyz'?
            'Ready for a Klipper sweep.':'Ready for a Klipper sweep. XYZ will home first.';
    }
}
function acquisitionRate(state){
    return state.boundary_gc&&state.supported_sample_rates_hz?.includes(400)?400:state.sample_rate_hz;
}
function paintSensorStatus(state,batch){
    $('piStatus').textContent=state?(state.source==='synthetic'?'Demo acquisition':
        (state.state==='capturing'?'Recording':'Ready')+' · '+acquisitionRate(state)+' Hz'):'Acquisition offline';
    const samples=batch?.sensors||{};
    const count=activePrinter?.layout.sensors.length||0;
    const ports=Array.from({length:count},(_,i)=>String(i).padStart(2,'0'));
    const passed=ports.filter(port=>samples[port]?.status==='OK').length;
    $('sensorStatusTime').textContent=batch?
        'Last capture · '+passed+'/'+ports.length+' OK · '+new Date(batch.captured_at).toLocaleString():'No sensor capture checked yet.';
    $('sensorStatusPorts').replaceChildren(...ports.map(port=>{
        const item=document.createElement('li');
        const name=document.createElement('strong');
        name.textContent=port;
        const sample=samples[port];
        item.append(name,' '+(sample?.status||(batch?'No data':'Unchecked')));
        if(sample)item.title=sample.issues.join(', ')||sample.samples.toLocaleString()+' samples';
        return item;
    }));
}
let sensorRefreshPending=false;
async function refreshSensorStatus(){
    const id=activePrinter?.id;
    if(!id||sensorRefreshPending)return;
    sensorRefreshPending=true;
    try{
        const status=await api('sensor-status?printer_id='+encodeURIComponent(id));
        if(id!==activePrinter?.id)return;
        piState=status.acquisition;
        const nextAxes=status.axes||{};
        if(JSON.stringify(nextAxes)!==JSON.stringify(installedAxes)){
            installedAxes=nextAxes;
            layout();
        }
        paintSensorStatus(piState,status.last_capture);
    }catch{
        if(id!==activePrinter?.id)return;
        piState=null;
        paintSensorStatus(null,null);
    }finally{
        sensorRefreshPending=false;
        readiness();
        if(id!==activePrinter?.id)void refreshSensorStatus();
    }
}
setInterval(refreshSensorStatus,8000);
async function checkSetup(){
    await profileReady;
    const url=$('printerUrl').value;
    const state=await api('setup/check',{url,pi_url:activePrinter.pi_url});
    setupState=state;
    printer=await api('printer',{url});
    piState=state.acquisition?.connected?state.acquisition:null;
    const standard=printer.macros.includes('TEST_RESONANCES_GRAPHS');
    $('printerStatus').textContent=state.printer.hostname+' · '+state.printer.state+' · '+state.printer.print_state;
    void refreshSensorStatus();
    $('macroStatus').textContent=standard?'Standard Klipper X/Y sweep available':state.activation_pending?
        'Test macros uploaded; restart required':state.missing.length?'Project test macros available to install':'Test macros installed';
    const connected=piState?.source==='pi'&&printer.info.state==='ready';
    $('connectionStatus').textContent=connected&&(standard||state.ready)?
        'Printer and acquisition connected. Select a test below.':(state.issues||[]).join(' · ')||'Connect the printer and Pi to begin.';
    installPlan=null;
    $('installMacros').disabled=true;
    if(workflow==='tests'&&state.printer.idle&&state.supported&&(state.missing.length||state.activation_pending)){
        installPlan=await api('setup/prepare',{url});
        $('installDetails').textContent=(standard?'Optional project macros. The standard Klipper sweep is ready.\n\n':'')+
            installPlan.summary.join('\n')+'\n\n'+installPlan.changes.map(c=>c.action+': '+c.path).join('\n');
        $('installMacros').disabled=false;
    }else $('installDetails').textContent='No installation required for this workflow.';
    if(workflow==='monitor')$('connectionStatus').textContent=connected?
        'Printer and acquisition connected. Monitoring records normal print motion.':'Connect the Pi acquisition device to monitor this printer.';
    readiness();
    return state;
}
$('connectPrinter').onclick=handle(async()=>{await checkSetup();await resumeCapture();});
$('installMacros').onclick=handle(async()=>{if(!installPlan)throw Error('Connect the printer to prepare installation');$('installMacros').disabled=true;$('macroStatus').textContent='Installing test macros…';try{let installed=await api('setup/install',{url:$('printerUrl').value,token:installPlan.token});if(installed.requires_restart){$('macroStatus').textContent='Restarting Klipper and checking macros…';await api('setup/activate',{url:$('printerUrl').value});}for(let attempt=0;attempt<20;attempt++){try{let state=await checkSetup();if(!state.missing.length&&!state.activation_pending){message('Printer setup complete.');return;}}catch(e){$('macroStatus').textContent='Waiting for Klipper to reconnect…';}await new Promise(r=>setTimeout(r,1000));}throw Error('Macros uploaded. Reconnect to check Klipper after restart.');}finally{readiness();}});
function chooseWorkflow(value){
    workflow=value;
    const monitoring=value==='monitor';
    for(const id of ['test','resonanceStats','resonanceViews','macroSetupStep','archive'])$(id).hidden=monitoring;
    $('printMonitor').hidden=!monitoring;
    $('acquisition').classList.toggle('monitor-setup',monitoring);
    $('workflowTests').setAttribute('aria-selected',String(!monitoring));
    $('workflowPrint').setAttribute('aria-selected',String(monitoring));
    $('fixtureOptions').hidden=monitoring;
    resetComparison();
    evidenceOptions(availableRecordings);
    if(!monitoring)plot();
    readiness();
}
$('workflowTests').onclick=()=>chooseWorkflow('tests');$('workflowPrint').onclick=()=>{chooseWorkflow('monitor');drawMonitorPSD();handle(followMonitor)();};
function drawMonitorPSD(){
    const {ctx,w,h}=canvas('monitorPSD');
    const left=48,right=w-15,top=20,bottom=h-32,rows=monitorHistory;
    const sensor=$('monitorSensor').value||'S01',axis=$('monitorAxis').value||'X';
    ctx.font='10px system-ui';ctx.fillStyle='#454545';
    if(!rows.length){ctx.fillText('Recorded windows will appear here',left,65);return;}
    const spectra=rows.map(row=>row.valid_print_interval&&row.collection_complete
        ?monitorSpectra[row.session_id]?.sensors?.[sensor]?.axes?.[axis]:null);
    const maximum=spectra.reduce((peak,series)=>(series?.psd||[]).reduce((max,value)=>Math.max(max,value),peak),0);
    const high=maximum?Math.ceil(Math.log10(maximum)):0,low=high-6,dy=(bottom-top)/rows.length;
    for(let i=0;i<rows.length;i++){
        const series=spectra[i],y=top+i*dy;
        if(!series?.frequency_hz?.length){
            ctx.save();ctx.beginPath();ctx.rect(left,y,right-left,dy);ctx.clip();
            ctx.fillStyle='#eeeeee';ctx.fillRect(left,y,right-left,dy);ctx.strokeStyle='#777777';
            for(let x=left-dy;x<right;x+=9){
                ctx.beginPath();ctx.moveTo(x,y+dy);ctx.lineTo(x+dy,y);ctx.stroke();
            }
            ctx.restore();
        }else{
            let bin=0;
            for(let f=1;f<150;f++){
                while(bin+1<series.frequency_hz.length&&series.frequency_hz[bin+1]<f)bin++;
                const power=Math.log10(Math.max(series.psd[bin],10**low));
                const fraction=Math.max(0,Math.min(1,(power-low)/(high-low)));
                const light=Math.round(97-fraction*83);
                ctx.fillStyle='hsl(0 0% '+light+'%)';
                ctx.fillRect(left+(f-1)/149*(right-left),y,Math.ceil((right-left)/149)+1,Math.ceil(dy));
            }
        }
        if(rows.length<14||i%Math.ceil(rows.length/10)===0){
            ctx.fillStyle='#454545';ctx.fillText(Number(rows[i].print_elapsed_s||0).toFixed(0)+'s',3,y+.6*dy);
        }
    }
    ctx.fillStyle='#454545';
    for(let f=25;f<=150;f+=25)ctx.fillText(String(f),left+(f-1)/149*(right-left)-7,bottom+18);
    ctx.fillText('Hz',right-9,h-2);ctx.fillText('PSD',left,12);
}

$('monitorSensor').onchange=drawMonitorPSD;$('monitorAxis').onchange=drawMonitorPSD;
$('monitorPSD').onclick=handle(async e=>{});
function monitorGapLabel(window) {
    if (window.gap_before_s == null) return '—';
    const gap = Number(window.gap_before_s).toFixed(2) + ' s';
    return window.gap_before_gc_s == null ? gap : gap + ' · GC ' + Number(window.gap_before_gc_s).toFixed(2) + ' s';
}
let selectedMonitorWindow=null,monitorIntervention="";
function drawMonitorWindow(){
    const selected=monitorHistory.find(row=>row.session_id===selectedMonitorWindow)||monitorHistory.at(-1);
    const sensor=$('monitorSensor').value||'S01';
    const axis=$('monitorAxis').value||'X';
    const trace=monitorSpectra[selected?.session_id]?.sensors?.[sensor]?.axes?.[axis];
    $('monitorWindowTitle').textContent=selected?'Window '+selected.window+' · '+muxName(sensor)+' '+axis+(monitorIntervention?' · '+monitorIntervention:''):'Window spectrum';
    const series=trace?.psd?.length?[[sensor,{frequency_hz:trace.frequency_hz,values:trace.psd},false]]:[];
    drawSpectrum('monitorWindowPSD',{series,band:[1,150],showCursor:false});
}
$('monitorPSD').addEventListener('click',e=>{
    const box=$('monitorPSD').getBoundingClientRect();
    const index=Math.floor((e.clientY-box.top-20)/(box.height-52)*monitorHistory.length);
    const row=monitorHistory[index];
    if(!row)return;
    $('monitorFollow').checked=false;
    selectedMonitorWindow=row.session_id;
    drawMonitorWindow();
});
for(const id of ['monitorSensor','monitorAxis','monitorFollow'])$(id).addEventListener('change',()=>{
    if($('monitorFollow').checked)selectedMonitorWindow=null;
    drawMonitorWindow();
});
async function monitorState(){
    const live=await api('monitor/status');
    monitorActive=['waiting','recording','paused','stopping'].includes(live.state);
    if(workflow!=='monitor'){readiness();return live;}
    const state=monitorViewedState||((live.printer_id||'k1-max')===(activePrinter?.id||'k1-max')?live:
        {state:'idle',window_count:0,windows:[],message:monitorActive?'A recording is active for '+(live.printer_name||'another printer'):'No active print recording for this printer'});
    $('monitorLive').hidden=!monitorViewedState;
    $('monitorBadge').textContent=state.state.toUpperCase();
    $('monitorStatus').textContent=state.message||state.state;
    $('monitorFilename').textContent=state.filename||'Waiting for print';
    $('monitorCount').textContent=state.window_count||0;
    $('stopMonitor').disabled=!monitorActive||!!monitorViewedState;
    $('downloadMonitor').hidden=!state.bundle_id||monitorActive&&!monitorViewedState;
    if(state.bundle_id)$('downloadMonitor').href='/api/bundles/'+state.bundle_id;
    monitorHistory=state.windows||[];
    monitorIntervention=state.conditions?.intervention||"";
    for(const window of monitorHistory){
        if(!monitorSpectra[window.session_id]){
            try{monitorSpectra[window.session_id]=await api('artifacts/'+window.session_id+'/spectra.json');}
            catch{monitorSpectra[window.session_id]={sensors:{}};}
        }
    }
    if($('monitorFollow').checked)selectedMonitorWindow=null;
    drawMonitorPSD();
    drawMonitorWindow();
    if(state.latest_session_id&&state.latest_session_id!==lastMonitorSession){
        lastMonitorSession=state.latest_session_id;
        await list();
    }
    $('monitorWindows').replaceChildren();
    for(const window of monitorHistory){
        const row=document.createElement('tr');
        for(const value of [window.print_elapsed_s==null?'—':Number(window.print_elapsed_s).toFixed(0)+' s',
            new Date(window.started_utc).toLocaleTimeString()+' – '+new Date(window.ended_utc).toLocaleTimeString(),
            monitorGapLabel(window),!window.collection_complete?'Incomplete':!window.valid_print_interval?'Print-state change':'Printing']){
            const cell=document.createElement('td');
            cell.textContent=value;
            row.append(cell);
        }
        const cell=document.createElement('td');
        const button=document.createElement('button');
        button.textContent='View PSD';
        button.onclick=()=>{
            $('monitorFollow').checked=false;
            selectedMonitorWindow=window.session_id;
            drawMonitorWindow();
            $('monitorWindowTitle').scrollIntoView({block:'nearest'});
        };
        cell.append(button);
        row.append(cell);
        $('monitorWindows').append(row);
    }
    readiness();
    return state;
}
async function listMonitors(){let rows=await api('monitors?printer_id='+encodeURIComponent(activePrinter?.id||'k1-max'));$('savedMonitors').replaceChildren();if(!rows.length){$('savedMonitors').textContent='No saved print recordings.';return;}for(let row of rows){let b=document.createElement('button');b.textContent=(row.demo?'Demo · ':'')+(row.conditions?.intervention?row.conditions.intervention+' · ':'')+(row.filename||'Print recording')+' · '+row.window_count+' windows';b.onclick=handle(async()=>{monitorViewedState=await api('monitors/'+row.monitor_id);$('monitorFollow').checked=false;lastMonitorSession=null;await monitorState();});$('savedMonitors').append(b);}}
$('monitorLive').onclick=handle(async()=>{monitorViewedState=null;lastMonitorSession=null;$('monitorFollow').checked=true;await followMonitor();});
async function followMonitor(){if(monitorPolling)return;monitorPolling=true;try{while(true){await monitorState();if(!monitorActive)break;await new Promise(r=>setTimeout(r,2000));}}finally{monitorPolling=false;readiness();await listMonitors();}}
async function startMonitoring(demo=false){monitorViewedState=null;lastMonitorSession=null;chooseWorkflow('monitor');await api('monitor/start',{printer_url:$('printerUrl').value,pi_url:activePrinter.pi_url,printer_id:activePrinter.id,conditions:recordingConditions(),window_s:Number($('monitorWindow').value),one_window:$('monitorMode').value==='window',toolhead:$('monitorToolhead').checked,demo});await followMonitor();}
$('startMonitor').onclick=handle(()=>startMonitoring(false));$('monitorDemo').onclick=handle(()=>startMonitoring(true));$('stopMonitor').onclick=handle(async()=>{await api('monitor/stop',{});await monitorState();});
$('recipe').onchange=()=>{
    const sweep=!!$('recipe').value;
    document.querySelectorAll('.sweep-input').forEach(label=>{label.hidden=!sweep;});
    $('durationControl').hidden=sweep;
    $('run').textContent=sweep?'Run sweep':'Start recording';
    readiness();
};
let polling=false,serverBusy=false;
function showCaptureJob(job){
    const finished=job.state==='complete';
    const other=job.printer_id&&job.printer_id!==activePrinter.id;
    $('captureProgress').hidden=job.state==='idle';
    $('jobStatus').textContent=(other?'Another printer · ':'')+
        (job.message||(job.state==='packaging'?'Packaging run on the Pi…':job.state));
    $('openCapture').hidden=!finished||other||!job.session_id;
    if(!$('openCapture').hidden)$('openCapture').href='/?recording='+encodeURIComponent(job.session_id);
}
async function poll(){
    if(polling)return;
    polling=true;
    serverBusy=true;
    readiness();
    try{
        while(true){
            const job=await api('job');
            showCaptureJob(job);
            if(job.state==='complete'){await list();break;}
            if(job.state==='error')throw Error(job.message);
            if(job.state==='idle')break;
            await new Promise(resolve=>setTimeout(resolve,1000));
        }
    }finally{polling=false;serverBusy=false;readiness();}
}
$('run').onclick=handle(async()=>{
    const macro=$('recipe').value||null;
    const inputs=macro?['sweepStart','sweepEnd']:['duration'];
    if(inputs.some(id=>!$(id).reportValidity()))return;
    const parameters=macro?{axes:$('sweepAxes').value,start_hz:Number($('sweepStart').value),end_hz:Number($('sweepEnd').value)}
        :{duration_s:Number($('duration').value)};
    if(macro&&parameters.start_hz>=parameters.end_hz)throw Error('Start frequency must be below end frequency.');
    $('run').disabled=true;
    $('captureProgress').hidden=false;
    $('jobStatus').textContent=macro?'Starting sweep…':'Starting recording…';
    $('openCapture').hidden=true;
    try{
        await api('capture',{printer_url:$('printerUrl').value,pi_url:activePrinter.pi_url,macro,
            conditions:recordingConditions(),printer_id:activePrinter.id,...parameters});
        await poll();
    }catch(error){
        $('jobStatus').textContent=error.message;
        throw error;
    }finally{readiness();}
});
function populatePrinters(){let picker=$('printerSelect');picker.replaceChildren();for(let item of printerProfiles){let option=document.createElement('option');option.value=item.id;option.textContent=printerProfiles.filter(p=>p.name===item.name).length>1?item.name+' · '+new URL(item.moonraker_url).hostname:item.name;picker.append(option);}if(activePrinter)picker.value=activePrinter.id;}
async function selectPrinter(item){activePrinter=item;profile=item.layout;localStorage.setItem('snb.printer',item.id);$('printerSelect').value=item.id;$('printerUrl').value=item.moonraker_url;$('activePrinterLabel').textContent=item.name;$('printerContext').textContent=item.name+' / '+item.layout.sensors.length+'-SENSOR ARRAY';$('layoutPrinterName').textContent=item.name;$('layoutDescription').textContent=item.model==='k1-max'?'R04 CAD chip-reference coordinates. Update them to match installed positions.':'Enter sensor coordinates for this printer. X right, Y rear and Z up; use one consistent origin.';$('geometryStatus').textContent=item.model==='k1-max'?'CAD nominal':'Configure coordinates';$('geomLabel').textContent=item.model==='k1-max'?'CAD layout · motion exaggerated':'Sensor layout · motion exaggerated';session=null;result=null;recordingId=null;baseline=null;baselineRecordingId=null;baseResult=null;sweepResponse=null;comparisonSweep=null;shapeEstimate=null;archivedSpectra=null;
$('shapeView').value='recording';$('shapeView').options[1].disabled=true;
$('monitorSensor').replaceChildren(...profile.sensors.map((sensor,i)=>new Option(sensorLabel({...sensor,mux_channel:i}),sensor.id)));
frameMotion=null;comparisonFrameMotion=null;shaperFrameSpectra=null;toolheadSpectra=null;installedAxes={};$('frameMotionMode').value='total';
$('fixedMountLayout').hidden=item.model!=='k1-max';
$('frequency').disabled=false;$('rigid').disabled=false;setupState=null;installPlan=null;piState=null;printer=null;monitorViewedState=null;lastMonitorSession=null;$('sessionName').textContent='No recording loaded';$('source').textContent='Load or record data';$('qualification').textContent='No data';$('qualificationDetail').textContent='Load a recording to check signal quality';$('shapeBadge').textContent='NO DATA';$('shapeReason').textContent='Load a recording to view sensor motion.';$('connectionStatus').textContent='Connect the printer to check readiness.';$('printerStatus').textContent='Not connected';paintSensorStatus(null,null);void refreshSensorStatus();$('macroStatus').textContent='Connect the printer to check test macros.';$('installMacros').disabled=true;$('recordingFiles').replaceChildren();$('metadata').textContent='No recording.';layout();plot();readiness();const savedConditions=JSON.parse(localStorage.getItem('snb.conditions.'+item.id)||'{}');for(const key of conditionKeys)$('condition_'+key).value=savedConditions[key]||'';resetComparison();await list();await listMonitors();await resumeCapture();if(workflow==='monitor')await monitorState();message('Selected '+item.name+'. Load a recording or connect to begin.');}
$('printerSelect').onchange=handle(async()=>selectPrinter(printerProfiles.find(p=>p.id===$('printerSelect').value)));
function editProfile(item=null){editingPrinter=item;$('profileName').value=item?.name||'';$('profileModel').value=item?.model||'custom';$('profilePrinterUrl').value=item?.moonraker_url||'';$('profilePiUrl').value=item?.pi_url||'http://127.0.0.1:8765';$('profileEditor').open=true;}
$('addPrinter').onclick=()=>editProfile();$('editPrinter').onclick=()=>editProfile(activePrinter);
$('savePrinter').onclick=handle(async()=>{let body={name:$('profileName').value,model:$('profileModel').value,moonraker_url:$('profilePrinterUrl').value,pi_url:$('profilePiUrl').value};if(editingPrinter){body.id=editingPrinter.id;body.revision=editingPrinter.revision;}let saved=await api('profiles/save',body);printerProfiles=await api('profiles');activePrinter=saved;populatePrinters();$('profileEditor').open=false;await selectPrinter(saved);});
const profileReady=api('profiles').then(async entries=>{printerProfiles=entries;activePrinter=entries.find(p=>p.id===localStorage.getItem('snb.printer'))||entries[0];populatePrinters();await selectPrinter(activePrinter);}).catch(e=>{message(e.message,true);throw e;});
const requestedRecording=new URLSearchParams(location.search).get('recording');
if(/^[a-f0-9]{32}$/.test(requestedRecording||''))profileReady.then(handle(async()=>{
    await openRecording(requestedRecording);
}));
window.addEventListener('resize',()=>{plot();if(workflow==='monitor'){drawMonitorPSD();drawMonitorWindow();}});layout();plot();drawShape();readiness();

const conditionKeys=['intervention','notes','support','enclosure','temperature','fan_policy','mounting','harness'];
let availableRecordings=[];
function recordingConditions(){
    const values=Object.fromEntries(conditionKeys.map(key=>[key,$('condition_'+key).value.trim()]));
    localStorage.setItem('snb.conditions.'+activePrinter.id,JSON.stringify(values));
    return values;
}
function recordingLabel(row){
    return [row.intervention,row.print_filename||row.test_recipe?.macro||'Sensor recording',row.id.slice(0,8)]
        .filter(Boolean).join(' · ');
}
function evidenceOptions(rows){
    availableRecordings=rows;
    const recordings=rows.filter(row=>workflow==='monitor'?!!row.monitor_id:!row.monitor_id);
    for(const id of ['referenceRecording','currentRecording','idleRecording','repeatRecordings']){
        const select=$(id),previous=[...select.selectedOptions].map(option=>option.value);
        select.replaceChildren();
        if(!select.multiple)select.append(new Option('Choose a recording','',true,true));
        for(const row of recordings){
            const label=new Date(row.modified*1000).toLocaleString()+' · '+(row.source==='synthetic'?'Demo · ':'')+recordingLabel(row);
            const option=new Option(label,row.id,false,previous.includes(row.id));
            select.append(option);
        }
    }
    $('compareHelp').textContent=workflow==='monitor'?'Compare equivalent windows from two recorded prints.':'Compare two recordings from this printer.';
    comparisonReady();
}
function comparisonReady(){
    const before=$('referenceRecording').value,after=$('currentRecording').value;
    $('compareRecordings').disabled=!before||!after||before===after;
}
function resetComparison(){
    evidenceReport=null;
    $('comparisonResults').hidden=true;
    $('saveReport').disabled=true;
    $('reportDetails').textContent='';
    $('reportStatus').textContent='Choose a Before and After recording.';
    comparisonReady();
}
for(const id of ['referenceRecording','currentRecording'])$(id).onchange=resetComparison;
let evidenceReport=null;
function showReport(report){
    evidenceReport=report;
    $('reportDetails').textContent=JSON.stringify(report,null,2);
    $('saveReport').disabled=false;
    const channels=(report.channels||[]).filter(row=>row.delta);
    $('comparisonResults').hidden=!channels.length;
    if(channels.length){
        const heading=document.createElement('tr');
        const before=report.inputs?.baseline?.intervention;
        const after=report.inputs?.current?.intervention;
        for(const text of ['Sensor',before?'Before · '+before:'Before',after?'After · '+after:'After','Peak change, Hz','RMS change, m/s²']){
            const cell=document.createElement('th');
            cell.scope='col';
            cell.textContent=text;
            heading.append(cell);
        }
        $('comparisonHead').replaceChildren(heading);
        $('comparisonRows').replaceChildren(...channels.map(channel=>{
            const row=document.createElement('tr');
            const format=entry=>entry.peak_hz.toFixed(1)+' Hz · '+entry.band_rms_m_s2.toFixed(3)+' m/s²';
            const delta=(value,digits)=>(value>0?'+':'')+value.toFixed(digits);
            const sensor=[muxName(channel.sensor_id,channel.mux_channel),channel.location_id].filter(Boolean).join(' · ');
            for(const text of [sensor,format(channel.baseline),format(channel.current),
                delta(channel.delta.peak_hz,1),delta(channel.delta.band_rms_m_s2,3)]){
                const cell=document.createElement('td');cell.textContent=text;row.append(cell);
            }
            return row;
        }));
        const band=report.processing.band_hz.join('–');
        const context=[...new Set(report.issues.filter(issue=>issue.severity==='different').map(issue=>issue.field.replace('conditions.','').replaceAll('_',' ')))];
        $('reportStatus').textContent=channels.length+' sensors · '+band+' Hz · '+
            (report.repeatability?.usable&&report.decision?report.decision.replaceAll('_',' '):'Observed change')+
            (context.length?' · Recorded differences: '+context.join(', '):'');
    }else{
        const issue=report.issues?.find(item=>['incompatible','invalid'].includes(item.severity));
        $('reportStatus').textContent=issue?.message||(report.pairs?'Fixture report saved below':
            (report.channels||[]).filter(row=>row.individual_psd_eligible).length+' sensors eligible for PSD; see report details.');
    }
}
$('auditRecording').onclick=handle(async()=>showReport(await api('audit',{session_id:$('currentRecording').value})));
function evidenceBody(){return {axis:Number($('comparisonAxis').value),band:[Number($('evidenceLow').value),Number($('evidenceHigh').value)]};}
$('compareRecordings').onclick=handle(async()=>{
    const before=$('referenceRecording').value,after=$('currentRecording').value;
    $('reportStatus').textContent='Comparing recordings…';
    const report=await api('compare',{...evidenceBody(),baseline_id:before,current_id:after,observed:true,
        repeat_ids:[...$('repeatRecordings').selectedOptions].map(option=>option.value)});
    if(before===$('referenceRecording').value&&after===$('currentRecording').value)showReport(report);
});
$('commonMotion').onclick=handle(async()=>showReport(await api('common-motion',{...evidenceBody(),fit_id:$('referenceRecording').value,validation_id:$('currentRecording').value,idle_id:$('idleRecording').value,frequency_hz:Number($('frequency').value)})));
$('saveReport').onclick=()=>{if(!evidenceReport)return;let url=URL.createObjectURL(new Blob([JSON.stringify(evidenceReport,null,2)],{type:'application/json'})),a=document.createElement('a');a.href=url;a.download='Shake-n-Bake-'+evidenceReport.schema+'-report.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);};
async function resumeCapture(){
    const job=await api('job');
    serverBusy=!['idle','complete','error'].includes(job.state);
    showCaptureJob(job);
    if(serverBusy)handle(poll)();
    readiness();
}
