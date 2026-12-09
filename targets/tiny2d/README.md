# tiny2d

A minimal 2D game engine for Rust built on miniquad.

## Quick Start

```bash
# Run the example
cargo run --example pong
```

**Controls:** W/S (left paddle), Up/Down arrows (right paddle)

## Usage

Add to `Cargo.toml`:
```toml
[dependencies]
tiny2d = "0.1.0"
```

Basic game:
```rust
use tiny2d::prelude::*;

struct MyGame {
    pos: Vec2,
}

impl Game for MyGame {
    fn init(&mut self, _engine: &mut Engine) {}
    
    fn update(&mut self, engine: &mut Engine) {
        let dt = engine.time().dt;
        if engine.input().key_down(KeyCode::Right) {
            self.pos.x += 200.0 * dt;
        }
    }
    
    fn render(&mut self, engine: &mut Engine) {
        engine.renderer().solid_quad(
            self.pos,
            Vec2::new(50.0, 50.0),
            Color::from_rgba(255, 0, 0, 255)
        );
    }
}

fn main() {
    run(MyGame { pos: Vec2::ZERO });
}
```

## API

### Core
- `Game` trait: `init()`, `update()`, `render()`
- `Engine`: Access to `time`, `input`, `renderer`

### Input
```rust
engine.input().key_down(KeyCode::Space)
engine.input().mouse_position()
```

### Rendering
```rust
renderer.solid_quad(pos, size, color)
renderer.textured_quad(pos, size, texture)
```

### Math
```rust
Vec2::new(x, y)
Color::from_rgba(r, g, b, a)
```

## Dependencies
- miniquad: Graphics and input
- glam: Math library
- bytemuck: GPU data handling
