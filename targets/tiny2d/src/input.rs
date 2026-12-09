use miniquad as mq;
use std::collections::HashSet;

pub type KeyCode = mq::KeyCode;

pub struct Input {
    down: HashSet<mq::KeyCode>,
    pressed: HashSet<mq::KeyCode>,
    released: HashSet<mq::KeyCode>,
    mouse_pos: (f32, f32),
    mouse_down: HashSet<mq::MouseButton>,
}

impl Input {
    pub fn new() -> Self {
        Self {
            down: HashSet::new(),
            pressed: HashSet::new(),
            released: HashSet::new(),
            mouse_pos: (0.0, 0.0),
            mouse_down: HashSet::new(),
        }
    }

    pub fn end_frame(&mut self) {
        self.pressed.clear();
        self.released.clear();
    }

    pub fn on_key_down(&mut self, key: mq::KeyCode) {
        if !self.down.contains(&key) {
            self.pressed.insert(key);
        }
        self.down.insert(key);
    }

    pub fn on_key_up(&mut self, key: mq::KeyCode) {
        self.down.remove(&key);
        self.released.insert(key);
    }

    pub fn on_mouse_move(&mut self, x: f32, y: f32) {
        self.mouse_pos = (x, y);
    }

    pub fn on_mouse_down(&mut self, b: mq::MouseButton) {
        self.mouse_down.insert(b);
    }

    pub fn on_mouse_up(&mut self, b: mq::MouseButton) {
        self.mouse_down.remove(&b);
    }

    // Queries
    pub fn key_down(&self, key: mq::KeyCode) -> bool {
        self.down.contains(&key)
    }
    pub fn key_pressed(&self, key: mq::KeyCode) -> bool {
        self.pressed.contains(&key)
    }
    pub fn key_released(&self, key: mq::KeyCode) -> bool {
        self.released.contains(&key)
    }
    pub fn mouse_position(&self) -> (f32, f32) {
        self.mouse_pos
    }
    pub fn mouse_down_btn(&self, b: mq::MouseButton) -> bool {
        self.mouse_down.contains(&b)
    }
}
