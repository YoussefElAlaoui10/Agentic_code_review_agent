use miniquad as mq;

pub struct Time {
    pub dt: f32,
    pub now: f64,
    last_time: f64,
}

impl Time {
    pub fn new() -> Self {
        Self {
            dt: 0.0,
            now: 0.0,
            last_time: 0.0,
        }
    }

    pub fn tick(&mut self, _ctx: &mut mq::Context) {
        // Use miniquad's time function
        let t = mq::date::now();
        self.dt = (t - self.last_time) as f32;
        self.now = t;
        self.last_time = t;
    }

    pub fn tick_simple(&mut self) {
        // Simple time update without context access
        // This is a fallback when we don't have context access
        use std::time::{SystemTime, UNIX_EPOCH};
        let t = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs_f64();
        self.dt = (t - self.last_time) as f32;
        self.now = t;
        self.last_time = t;
    }
}
