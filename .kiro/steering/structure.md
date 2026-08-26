# Project Structure

```
2048/
├── Dockerfile              # nginx:alpine image serving game/ on port 80
├── README.md
└── game/                   # everything served to the browser lives here
    ├── index.html          # entry point; loads all scripts/styles
    ├── favicon.ico
    ├── meta/                # apple touch icons / startup images
    ├── style/
    │   ├── main.scss        # source styles (partials via helpers.scss)
    │   ├── main.css         # compiled output, checked into git
    │   └── fonts/           # Clear Sans webfont + its own css
    └── js/
        ├── application.js              # bootstraps GameManager on load
        ├── game_manager.js             # core game logic/state, move & merge rules
        ├── grid.js                     # grid data structure (cells, positions)
        ├── tile.js                     # tile model (position, value)
        ├── html_actuator.js            # DOM rendering of grid/tiles/score/messages
        ├── keyboard_input_manager.js   # input handling: keyboard, touch/swipe, restart/retry buttons
        ├── local_storage_manager.js    # persistence of game state, score, best score
        ├── animframe_polyfill.js
        ├── bind_polyfill.js
        └── classlist_polyfill.js
```

## Conventions

- Each `.js` file defines a single constructor/module attached to the global scope (e.g. `GameManager`, `Grid`, `Tile`) — no module system (no CommonJS/ES modules)
- Prototype-based "classes": methods defined via `Thing.prototype.method = function () {}`
- `game_manager.js` is the central coordinator: wires together `InputManager`, `Actuator`, and `StorageManager` (dependency injection via constructor params), and owns the game loop logic (move, merge, win/loss detection)
- `html_actuator.js` is the only file that touches the DOM for rendering — keep rendering logic there, not in `game_manager.js` or `grid.js`
- `keyboard_input_manager.js` is the only file that binds input events (keydown, touch, click) — emits events (`move`, `restart`, `keepPlaying`) that `game_manager.js` listens to via `.on()`
- Script load order in `index.html` matters: polyfills → input/actuator → grid/tile → storage → game_manager → application. Preserve this order if adding new scripts.
- Load event to bootstrap the game lives in `application.js`
