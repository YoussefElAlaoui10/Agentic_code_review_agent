#![warn(unused_must_use, clippy::all, clippy::pedantic)]

mod assets;
mod input;
mod math;
mod renderer2d;
mod time;

pub use assets::Texture;
pub use input::{Input, KeyCode};
pub use math::{Color, Mat3, Rect, Vec2};
pub use renderer2d::{Camera2D, Renderer2D};
pub use time::Time;

use miniquad as mq;
use std::sync::{Arc, Mutex};

/// Trait your game implements.
pub trait Game {
    fn init(&mut self, _e: &mut Engine) {}
    fn update(&mut self, _e: &mut Engine) {}
    fn render(&mut self, _e: &mut Engine) {}
}

/// The engine state exposed to the user's game.
pub struct Engine {
    time: Time,
    input: Input,
    renderer: Renderer2D,
}

impl Engine {
    pub fn time(&self) -> &Time {
        &self.time
    }
    pub fn input(&self) -> &Input {
        &self.input
    }
    pub fn renderer(&mut self) -> &mut Renderer2D {
        &mut self.renderer
    }

    // asset helpers
    pub fn make_solid_texture(&mut self, rgba: [u8; 4]) -> Texture {
        self.renderer.make_solid_texture(rgba)
    }
}

/// Internal app wrapper that bridges miniquad callbacks to the Engine + Game.
struct App<G: Game> {
    game: G,
    engine: Engine,
    renderer: Arc<Mutex<Renderer2D>>,
}

impl<G: Game> App<G> {
    fn new(mut game: G) -> Self {
        let mut renderer = Renderer2D::new();
        // Default camera: 0..width, 0..height with origin at center (nice for games)
        let camera = Camera2D::new_centered(960.0, 540.0);
        renderer.set_camera(camera);

        let mut eng = Engine {
            time: Time::new(),
            input: Input::new(),
            renderer: renderer.clone(),
        };

        game.init(&mut eng);

        Self {
            game,
            engine: eng,
            renderer: Arc::new(Mutex::new(renderer)),
        }
    }
}

impl<G: Game> mq::EventHandler for App<G> {
    fn update(&mut self, _ctx: &mut mq::Context) {
        // Update time using the context
        self.engine.time.tick(_ctx);
        self.game.update(&mut self.engine);
        self.engine.input.end_frame(); // clear per-frame transitions
    }

    fn draw(&mut self, ctx: &mut mq::Context) {
        // Begin rendering
        self.engine
            .renderer
            .begin(ctx, Color::from_rgba(0, 0, 0, 255));

        // Let the game render its objects
        self.game.render(&mut self.engine);

        // End rendering
        self.engine.renderer.end(ctx);
    }

    fn key_down_event(
        &mut self,
        _ctx: &mut mq::Context,
        keycode: mq::KeyCode,
        _mods: mq::KeyMods,
        _repeat: bool,
    ) {
        self.engine.input.on_key_down(keycode);
    }

    fn key_up_event(&mut self, _ctx: &mut mq::Context, keycode: mq::KeyCode, _mods: mq::KeyMods) {
        self.engine.input.on_key_up(keycode);
    }

    fn mouse_motion_event(&mut self, _ctx: &mut mq::Context, x: f32, y: f32) {
        self.engine.input.on_mouse_move(x, y);
    }

    fn mouse_button_down_event(
        &mut self,
        _ctx: &mut mq::Context,
        btn: mq::MouseButton,
        _x: f32,
        _y: f32,
    ) {
        self.engine.input.on_mouse_down(btn);
    }

    fn mouse_button_up_event(
        &mut self,
        _ctx: &mut mq::Context,
        btn: mq::MouseButton,
        _x: f32,
        _y: f32,
    ) {
        self.engine.input.on_mouse_up(btn);
    }

    fn resize_event(&mut self, _ctx: &mut mq::Context, width: f32, height: f32) {
        // keep centered camera on resize
        let cam = Camera2D::new_centered(width, height);
        if let Ok(mut renderer) = self.renderer.lock() {
            renderer.set_camera(cam);
        }
    }
}

/// Run the game with default window options.
pub fn run<G: Game + 'static>(game: G) {
    let conf = mq::conf::Conf {
        window_title: String::from("tiny2d"),
        window_width: 960,
        window_height: 540,
        high_dpi: true,
        ..Default::default()
    };
    mq::start(conf, move |_ctx| Box::new(App::new(game)));
}

// Re-exports for convenience when building games
pub mod prelude {
    pub use crate::{
        Camera2D, Color, Engine, Game, Input, KeyCode, Rect, Renderer2D, Texture, Time, Vec2, run,
    };
}
