#[cfg(not(windows))]
fn main() {
    eprintln!("sampleprof is Windows only (use perf / callgrind elsewhere)");
}

#[cfg(windows)]
mod common;

#[cfg(windows)]
fn main() {
    win::main();
}

#[cfg(windows)]
mod win {
    use std::collections::HashMap;
    use std::ffi::c_void;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    use sts2env::search::*;
    use sts2env::*;
    use sts2sim::engine::ACTION_SPACE;

    type Handle = *mut c_void;

    #[repr(C)]
    struct ThreadEntry32 {
        size: u32,
        usage: u32,
        thread_id: u32,
        owner_pid: u32,
        base_pri: i32,
        delta_pri: i32,
        flags: u32,
    }

    #[repr(C, align(16))]
    struct Context {
        bytes: [u8; 1232],
    }

    #[repr(C)]
    struct SymbolInfo {
        size_of_struct: u32,
        type_index: u32,
        reserved: [u64; 2],
        index: u32,
        size: u32,
        mod_base: u64,
        flags: u32,
        value: u64,
        address: u64,
        register: u32,
        scope: u32,
        tag: u32,
        name_len: u32,
        max_name_len: u32,
        name: [u8; 512],
    }

    #[repr(C)]
    struct Line64 {
        size_of_struct: u32,
        key: *mut c_void,
        line: u32,
        file: *const u8,
        address: u64,
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentProcess() -> Handle;
        fn GetCurrentProcessId() -> u32;
        fn GetCurrentThreadId() -> u32;
        fn CreateToolhelp32Snapshot(flags: u32, pid: u32) -> Handle;
        fn Thread32First(snap: Handle, e: *mut ThreadEntry32) -> i32;
        fn Thread32Next(snap: Handle, e: *mut ThreadEntry32) -> i32;
        fn OpenThread(access: u32, inherit: i32, id: u32) -> Handle;
        fn SuspendThread(h: Handle) -> u32;
        fn ResumeThread(h: Handle) -> u32;
        fn GetThreadContext(h: Handle, c: *mut Context) -> i32;
        fn CloseHandle(h: Handle) -> i32;
        fn Sleep(ms: u32);
        fn GetModuleHandleW(name: *const u16) -> Handle;
    }
    #[link(name = "winmm")]
    extern "system" {
        fn timeBeginPeriod(ms: u32) -> u32;
    }
    #[link(name = "dbghelp")]
    extern "system" {
        fn SymSetOptions(o: u32) -> u32;
        fn SymInitialize(p: Handle, path: *const u8, invade: i32) -> i32;
        fn SymFromAddr(p: Handle, addr: u64, disp: *mut u64, s: *mut SymbolInfo) -> i32;
        fn SymGetLineFromAddr64(p: Handle, addr: u64, disp: *mut u32, l: *mut Line64) -> i32;
    }

    const TH32CS_SNAPTHREAD: u32 = 0x4;
    const THREAD_SUSPEND_RESUME: u32 = 0x2;
    const THREAD_GET_CONTEXT: u32 = 0x8;

    fn threads(me: u32) -> Vec<u32> {
        let mut v = vec![];
        unsafe {
            let snap = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
            let pid = GetCurrentProcessId();
            let mut e = ThreadEntry32 { size: std::mem::size_of::<ThreadEntry32>() as u32, usage: 0, thread_id: 0, owner_pid: 0, base_pri: 0, delta_pri: 0, flags: 0 };
            let mut ok = Thread32First(snap, &mut e);
            while ok != 0 {
                if e.owner_pid == pid && e.thread_id != me {
                    v.push(e.thread_id);
                }
                ok = Thread32Next(snap, &mut e);
            }
            CloseHandle(snap);
        }
        v
    }

    const CONTEXT_FULL: u32 = 0x0010_000B;
    const DEPTH: usize = 40;

    #[link(name = "kernel32")]
    extern "system" {
        fn RtlLookupFunctionEntry(pc: u64, base: *mut u64, hist: *mut c_void) -> *mut c_void;
        fn RtlVirtualUnwind(kind: u32, base: u64, pc: u64, fe: *mut c_void, ctx: *mut Context, data: *mut *mut c_void, est: *mut u64, nv: *mut c_void) -> *mut c_void;
    }

    // The stack of a suspended thread (top first); no allocation while it is suspended (it may hold the heap lock).
    unsafe fn walk(c: &mut Context, out: &mut [u64; DEPTH]) -> usize {
        let rd = |c: &Context, o: usize| u64::from_le_bytes(c.bytes[o..o + 8].try_into().unwrap());
        let mut n = 0;
        while n < DEPTH {
            let rip = rd(c, 0xF8);
            if rip == 0 {
                break;
            }
            out[n] = rip;
            n += 1;
            let mut base = 0u64;
            let fe = RtlLookupFunctionEntry(rip, &mut base, std::ptr::null_mut());
            if fe.is_null() {
                let rsp = rd(c, 0x98);
                if rsp == 0 || rsp % 8 != 0 {
                    break;
                }
                let ret = *(rsp as *const u64);
                c.bytes[0xF8..0x100].copy_from_slice(&ret.to_le_bytes());
                c.bytes[0x98..0xA0].copy_from_slice(&(rsp + 8).to_le_bytes());
            } else {
                let (mut data, mut est) = (std::ptr::null_mut(), 0u64);
                RtlVirtualUnwind(0, base, rip, fe, c, &mut data, &mut est, std::ptr::null_mut());
            }
        }
        n
    }

    fn sampler(stop: Arc<AtomicBool>) -> Vec<Vec<u64>> {
        let me = unsafe { GetCurrentThreadId() };
        let mut out = vec![];
        let mut handles: HashMap<u32, Handle> = HashMap::new();
        let mut tick = 0u32;
        let mut st = [0u64; DEPTH];
        unsafe { timeBeginPeriod(1) };
        while !stop.load(Ordering::Relaxed) {
            if tick % 100 == 0 {
                for id in threads(me) {
                    handles.entry(id).or_insert_with(|| unsafe { OpenThread(THREAD_SUSPEND_RESUME | THREAD_GET_CONTEXT, 0, id) });
                }
            }
            tick += 1;
            for (_, &h) in handles.iter() {
                if h.is_null() {
                    continue;
                }
                let n = unsafe {
                    if SuspendThread(h) == u32::MAX {
                        continue;
                    }
                    let mut c = Context { bytes: [0; 1232] };
                    c.bytes[0x30..0x34].copy_from_slice(&CONTEXT_FULL.to_le_bytes());
                    let n = if GetThreadContext(h, &mut c) != 0 { walk(&mut c, &mut st) } else { 0 };
                    ResumeThread(h);
                    n
                };
                if n > 0 {
                    out.push(st[..n].to_vec());
                }
            }
            unsafe { Sleep(1) };
        }
        out
    }

    fn hash(o: &[f32]) -> u64 {
        let mut h = 0xcbf29ce484222325u64;
        for (i, x) in o.iter().enumerate() {
            if x.to_bits() != 0 {
                h = (h ^ x.to_bits() as u64 ^ (i as u64) << 32).wrapping_mul(0x100000001b3);
            }
        }
        h ^ (h >> 29)
    }

    fn env_work(path: &str, n: usize, steps: usize) {
        let v: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        let mut scen = vec![];
        for sj in v.as_array().unwrap().iter().take(4000) {
            let Ok((sc, ex)) = sts2diff::convert::scenario_ex(sj) else { continue };
            if sc.validate().is_ok() {
                scen.push((sc, ex));
            }
        }
        let cfg = RewardConfig { win: 1.0, loss: -1.0, hp_bonus: 0.5, turn_cap: 30 };
        let mut env = BatchEnv::try_new(n, Box::new(PoolScenario::with_extras(scen)), cfg, 600, 1000).unwrap();
        let osz = OBS;
        let (mut obs, mut mask) = (vec![0f32; n * osz], vec![0u8; n * ACTION_SPACE]);
        let (mut rew, mut done, mut oc, mut ill) = (vec![0f32; n], vec![0u8; n], vec![0i8; n], vec![0u8; n]);
        env.observe_all(&mut obs, &mut mask).unwrap();
        let mut acts = vec![0i32; n];
        for _ in 0..steps {
            for i in 0..n {
                let hr = hash(&obs[i * osz..(i + 1) * osz]);
                let m = &mask[i * ACTION_SPACE..(i + 1) * ACTION_SPACE];
                let legal: Vec<usize> = (0..ACTION_SPACE).filter(|&a| m[a] > 0).collect();
                acts[i] = legal[((hr >> 17) % legal.len() as u64) as usize] as i32;
            }
            env.step(&acts, StepOut { obs: &mut obs, mask: &mut mask, reward: &mut rew, done: &mut done, outcome: &mut oc, illegal: &mut ill }).unwrap();
        }
    }

    fn search_work(path: &str, n_fights: usize, roots: usize) {
        let (m, k) = (5, 32);
        let v: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        let mut scen = vec![];
        for sj in v.as_array().unwrap() {
            let sj = sj.get("scenario").filter(|_| sj.get("deck").is_none()).unwrap_or(sj);
            let Ok((sc, ex)) = sts2diff::convert::scenario_ex(sj) else { continue };
            if sc.validate().is_ok() {
                scen.push((sc, ex));
            }
            if scen.len() == n_fights {
                break;
            }
        }
        let jobs: Vec<(u32, u64)> = (0..scen.len()).map(|i| (i as u32, 101 * 1_000_003 + i as u64)).collect();
        let cfg = SearchCfg { m, k, roll_cap: 120, leaf_turns: 2, turn_cap: 30, val_w: HEAD_NC, ..SearchCfg::default() };
        let mut eng = SearchEngine::new(scen, jobs, roots, cfg, 1, true).unwrap();
        let osz = OBS;
        let cap = eng.shared_rows();
        let (mut obs, mut mask, mut pk, mut pu, mut vk) = (vec![0f32; cap * osz], vec![0u8; cap * ACTION_SPACE], vec![0u8; cap], vec![0f32; cap], vec![0u8; cap]);
        let stride = 2 * m + 1;
        let (mut pol, mut val) = (vec![0f32; cap * stride], vec![0f32; cap * HEAD_NC]);
        let (mut np, mut nv) = eng.advance_shared(None, None, &mut obs, &mut mask, &mut pk, &mut pu, &mut vk).unwrap();
        while np + nv > 0 {
            for r in 0..np {
                let h = hash(&obs[r * osz..(r + 1) * osz]);
                let mk = &mask[r * ACTION_SPACE..(r + 1) * ACTION_SPACE];
                let mut legal: Vec<(u64, usize)> = (0..ACTION_SPACE).filter(|&a| mk[a] > 0).map(|a| ((h ^ a as u64).wrapping_mul(0x9E3779B97F4A7C15) >> 16, a)).collect();
                legal.sort_unstable();
                let o = &mut pol[r * stride..(r + 1) * stride];
                for j in 0..m {
                    o[j] = legal.get(j).map_or(0, |x| x.1) as f32;
                    o[m + j] = if j < legal.len() { 1.0 / legal.len().min(m) as f32 } else { 0.0 };
                }
                o[2 * m] = legal[(h as usize >> 7) % legal.len()].1 as f32;
            }
            for r in 0..nv {
                let row = cap - 1 - r;
                let h = hash(&obs[row * osz..(row + 1) * osz]);
                let p = &mut val[r * HEAD_NC..(r + 1) * HEAD_NC];
                p.fill(0.0);
                p[0] = (h % 1000) as f32 / 1000.0;
                p[1] = 1.0 - p[0];
            }
            (np, nv) = eng.advance_shared(Some(&pol[..np * stride]), Some(&val[..nv * HEAD_NC]), &mut obs, &mut mask, &mut pk, &mut pu, &mut vk).unwrap();
        }
    }

    // Finder workloads on eval fights (`FIGHTS=i,j`), `reps` jobs per fight on rayon: label = one `LabelRun::Direct` run of
    // `budget` steps; pimc = 6 blind PIMC decisions, N 20, S `budget`.
    fn finder_work(mode: &str, budget: u64, reps: u64) {
        use rayon::prelude::*;
        use sts2env::exact::blind::{decide, Pimc};
        use sts2env::exact::finders::{label_run, LabelRun};
        use sts2env::exact::objective::end_of;
        use sts2env::exact::{Price, Root};
        let only: Vec<u64> = std::env::var("FIGHTS").map_or(vec![0], |s| s.split(',').map(|x| x.parse().unwrap()).collect());
        let fights = super::common::eval_fights(only.len(), &only, 0, "");
        let jobs: Vec<(usize, u64)> = (0..fights.len()).flat_map(|f| (0..reps).map(move |r| (f, r))).collect();
        let steps: u64 = jobs
            .par_iter()
            .map(|&(fi, r)| {
                let (idx, _, cx) = &fights[fi];
                if mode == "label" {
                    label_run(cx, LabelRun::Direct, &[budget], (*idx as u64) << 8 | r).0[0].steps
                } else if mode == "play" {
                    let t0 = std::time::Instant::now();
                    let o = sts2env::exact::blind::play(cx, &Price::default(), None, Pimc { n: 20, s: budget, blind: true, ..Pimc::default() }, r);
                    println!("job f{idx} r{r}: {} decisions, {:.0} steps/s, {:.1}s", o.decisions, o.steps as f64 / t0.elapsed().as_secs_f64(), t0.elapsed().as_secs_f64());
                    o.steps
                } else {
                    let p = Price::default();
                    let (root, mut c, mut n) = (Root::of(cx), cx.clone(), 0);
                    for i in 0..6u64 {
                        if end_of(&c, &p).is_some() {
                            break;
                        }
                        let d = decide(&c, root, &p, None, Pimc { n: 20, s: budget, blind: true, ..Pimc::default() }, i ^ r << 32);
                        n += d.steps;
                        let Some(a) = d.action else { break };
                        assert!(c.step(a));
                    }
                    n
                }
            })
            .sum();
        println!("{} jobs, {steps} finder steps", jobs.len());
    }

    fn idle(f: &str) -> bool {
        f.contains("Wait") || f.contains("DelayExecution") || f.contains("RemoveIoCompletion")
    }

    pub fn main() {
        let args: Vec<String> = std::env::args().collect();
        let mode = args.get(1).expect("env | search | label | pimc").clone();
        let path = args.get(2).cloned().unwrap_or_default();
        let arg = |i: usize, d: usize| args.get(i).and_then(|s| s.parse().ok()).unwrap_or(d);
        let stop = Arc::new(AtomicBool::new(false));
        let s2 = stop.clone();
        let t = std::thread::spawn(move || sampler(s2));
        let t0 = std::time::Instant::now();
        match mode.as_str() {
            "env" => env_work(&path, arg(3, 256), arg(4, 200)),
            "search" => search_work(&path, arg(3, 32), arg(4, 16)),
            // `label|pimc <budget> <reps>`
            _ => finder_work(&mode, arg(2, 320_000) as u64, arg(3, 16) as u64),
        }
        stop.store(true, Ordering::Relaxed);
        let samples = t.join().unwrap();
        println!("{mode}: {:.2}s, {} samples", t0.elapsed().as_secs_f64(), samples.len());
        let proc_ = unsafe { GetCurrentProcess() };
        unsafe {
            SymSetOptions(0x2 | 0x10);
            let dir = std::env::current_exe().unwrap().parent().unwrap().to_string_lossy().into_owned() + "\0";
            SymInitialize(proc_, dir.as_ptr(), 1);
        }
        let exe = unsafe { GetModuleHandleW(std::ptr::null()) } as u64;
        // address -> (function, file:line, in the exe)
        let mut cache: HashMap<u64, (String, String, bool)> = HashMap::new();
        let mut sym = |ip: u64| -> (String, String, bool) {
            cache
                .entry(ip)
                .or_insert_with(|| unsafe {
                    let mut s: SymbolInfo = std::mem::zeroed();
                    s.size_of_struct = 88;
                    s.max_name_len = 511;
                    let mut disp = 0u64;
                    let (name, base) = if SymFromAddr(proc_, ip, &mut disp, &mut s) != 0 {
                        (String::from_utf8_lossy(&s.name[..s.name_len.min(511) as usize]).into_owned(), s.mod_base)
                    } else {
                        (format!("exe+{:x}", ip.wrapping_sub(exe)), 0)
                    };
                    let mut ln: Line64 = std::mem::zeroed();
                    ln.size_of_struct = std::mem::size_of::<Line64>() as u32;
                    let mut d32 = 0u32;
                    let line = if SymGetLineFromAddr64(proc_, ip, &mut d32, &mut ln) != 0 {
                        let file = std::ffi::CStr::from_ptr(ln.file as *const std::ffi::c_char).to_string_lossy().into_owned();
                        let short = file.rsplit(['\\', '/']).take(2).collect::<Vec<_>>().into_iter().rev().collect::<Vec<_>>().join("/");
                        format!("{short}:{}", ln.line)
                    } else {
                        String::from("?")
                    };
                    let own = base == exe || name.starts_with("exe+");
                    (name, line, own)
                })
                .clone()
        };
        type Tally = HashMap<String, u64>;
        let (mut self_fn, mut incl, mut by_line, mut blocked, mut ext) = (Tally::new(), Tally::new(), Tally::new(), Tally::new(), Tally::new());
        let mut n_idle = 0u64;
        let mut dump = std::env::var("STACKS").ok().map(|p| std::io::BufWriter::new(std::fs::File::create(p).unwrap()));
        for st in &samples {
            if let Some(w) = dump.as_mut() {
                use std::io::Write;
                writeln!(w, "{}", st.iter().map(|&ip| sym(ip).0).collect::<Vec<_>>().join(";")).unwrap();
            }
            let frames: Vec<(String, String, bool)> = st.iter().map(|&ip| sym(ip)).collect();
            let top = &frames[0];
            let is_idle = idle(&top.0);
            n_idle += is_idle as u64;
            *self_fn.entry(format!("{}{}", if is_idle { "[idle] " } else { "" }, top.0)).or_default() += 1;
            let own: Vec<&str> = frames.iter().filter(|f| f.2).take(3).map(|f| f.0.as_str()).collect();
            if is_idle {
                // what an idle thread waits under: its first frames in the exe
                *blocked.entry(format!("{} <- {}", top.0, own.join(" <- "))).or_default() += 1;
                continue;
            }
            *by_line.entry(top.1.clone()).or_default() += 1;
            if !top.2 {
                // busy outside the exe (allocator, kernel): the exe frames that called in
                *ext.entry(format!("{} <- {}", top.0, own.join(" <- "))).or_default() += 1;
            }
            let mut seen = std::collections::HashSet::new();
            for f in &frames {
                if seen.insert(&f.0) {
                    *incl.entry(f.0.clone()).or_default() += 1;
                }
            }
        }
        let busy = (samples.len() as u64 - n_idle).max(1) as f64;
        println!("{busy} busy samples ({n_idle} idle)");
        let show = |title: &str, m: Tally, k: usize, of: f64| {
            let mut v: Vec<_> = m.into_iter().collect();
            v.sort_by(|a, b| b.1.cmp(&a.1));
            println!("--- {title} ---");
            for (f, n) in v.iter().take(k) {
                println!("{:6.2}%  {}", 100.0 * *n as f64 / of, f.chars().take(200).collect::<String>());
            }
        };
        let all = samples.len().max(1) as f64;
        let top_k = arg(6, 45);
        show("functions (self, % of busy; [idle] % of busy too)", self_fn, top_k, busy);
        show("inclusive (% of busy)", incl, top_k, busy);
        show("busy outside the exe <- exe callers (% of busy)", ext, 25, busy);
        show("idle: wait function <- first exe frames (% of all samples)", blocked, 25, all);
        show("lines (% of busy)", by_line, 30, busy);
    }
}
