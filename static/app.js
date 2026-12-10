const $ = (id) => document.getElementById(id);
const state = { video: null, audio: null, job: null, timer: null };

async function upload(file) {
  const r = await fetch('/api/upload?name=' + encodeURIComponent(file.name), {
    method: 'POST',
    body: file,
  });
  if (!r.ok) throw new Error('上传失败');
  return r.json();
}

function humanSize(sec) {
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return m > 0 ? `${m}分${s}秒` : `${s}秒`;
}

async function pickVideo(file) {
  if (!file) return;
  $('videoName').textContent = file.name;
  $('videoMeta').textContent = '上传中…';
  try {
    const data = await upload(file);
    state.video = data.id;
    state.audio = null;
    $('audioName').textContent = '未选择（默认用视频原声）';
    const meta = data.meta || {};
    $('videoMeta').textContent = meta.duration
      ? `${humanSize(meta.duration)} · ${meta.width}×${meta.height} · ${meta.has_audio ? '含音轨' : '无音轨'}`
      : '已上传';
    $('analyzeBtn').disabled = false;
    $('renderBtn').disabled = true;
    $('result').classList.add('hidden');
    resetAnalyze();
  } catch (e) {
    $('videoMeta').textContent = '上传失败：' + e.message;
  }
}

function resetAnalyze() {
  $('bpm').textContent = '—';
  $('dur').textContent = '—';
  $('beatCount').textContent = '—';
  $('analyzeMsg').textContent = '点击“开始分析”，检测音乐的节拍。';
}

$('videoInput').addEventListener('change', (e) => pickVideo(e.target.files[0]));

const drop = $('videoDrop');
['dragenter', 'dragover'].forEach((ev) => drop.addEventListener(ev, (e) => {
  e.preventDefault();
  drop.classList.add('over');
}));
['dragleave', 'drop'].forEach((ev) => drop.addEventListener(ev, (e) => {
  e.preventDefault();
  drop.classList.remove('over');
}));
drop.addEventListener('drop', (e) => pickVideo(e.dataTransfer.files[0]));

$('audioInput').addEventListener('change', async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  $('audioName').textContent = '上传中…';
  try {
    const data = await upload(file);
    state.audio = data.id;
    $('audioName').textContent = file.name;
  } catch (err) {
    $('audioName').textContent = '上传失败';
  }
});

$('analyzeBtn').addEventListener('click', async () => {
  if (!state.video) return;
  $('analyzeBtn').disabled = true;
  $('analyzeMsg').textContent = '正在提取音频并检测节拍…';
  try {
    const r = await fetch('/api/analyze', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ video: state.video, audio: state.audio }),
    });
    const data = await r.json();
    if (!r.ok || data.error) throw new Error(data.error || '分析失败');
    $('bpm').textContent = data.bpm;
    $('dur').textContent = data.duration;
    $('beatCount').textContent = data.beats;
    const skip = data.offset > 0.3 ? `已自动跳过片头黑屏 ${data.offset} 秒；` : '';
    $('analyzeMsg').textContent = `${skip}节拍检测完成，共 ${data.beats} 个节拍点。可以开始渲染了。`;
    $('renderBtn').disabled = false;
  } catch (e) {
    $('analyzeMsg').textContent = '分析失败：' + e.message;
    $('renderBtn').disabled = true;
  } finally {
    $('analyzeBtn').disabled = false;
  }
});

$('renderBtn').addEventListener('click', async () => {
  if (!state.video) return;
  $('renderBtn').disabled = true;
  $('result').classList.add('hidden');
  $('bar').style.width = '0%';
  $('jobMsg').textContent = '提交任务…';
  try {
    const r = await fetch('/api/render', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        video: state.video,
        audio: state.audio,
        beats_per_cut: $('density').value,
        zoom: $('zoom').value,
      }),
    });
    const data = await r.json();
    if (!r.ok || data.error) throw new Error(data.error || '提交失败');
    state.job = data.job;
    poll();
  } catch (e) {
    $('jobMsg').textContent = '失败：' + e.message;
    $('renderBtn').disabled = false;
  }
});

async function poll() {
  clearTimeout(state.timer);
  if (!state.job) return;
  try {
    const r = await fetch('/api/job/' + state.job);
    const data = await r.json();
    if (data.error) throw new Error(data.error);
    $('bar').style.width = (data.progress || 0) + '%';
    $('jobMsg').textContent = `${data.message} ${data.progress ? '· ' + data.progress + '%' : ''}`;
    if (data.status === 'done') {
      $('result').classList.remove('hidden');
      $('player').src = '/api/preview?id=' + state.job;
      const name = encodeURIComponent($('outName').value || '卡点成片');
      $('download').href = `/api/download?id=${state.job}&name=${name}`;
      $('renderBtn').disabled = false;
      return;
    }
    if (data.status === 'error') {
      $('jobMsg').textContent = '渲染失败：' + (data.error || '未知错误');
      $('renderBtn').disabled = false;
      return;
    }
    state.timer = setTimeout(poll, 800);
  } catch (e) {
    $('jobMsg').textContent = '状态查询失败：' + e.message;
    state.timer = setTimeout(poll, 1500);
  }
}
