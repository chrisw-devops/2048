# Tech Stack

- Plain HTML5, CSS3 (compiled from SCSS), and vanilla JavaScript (ES5-style, no ES modules, no build transpilation)
- No JS framework, no package manager, no bundler — scripts are loaded directly via `<script>` tags in `game/index.html`, in dependency order (polyfills first, then managers/UI, then `application.js` which bootstraps the game)
- No package.json / npm dependencies in this repo
- SCSS (`game/style/main.scss`, `helpers.scss`) compiles to the checked-in `game/style/main.css`. There is no automated build step in-repo — if editing `.scss` files, compile with any Sass compiler (e.g. `sass game/style/main.scss game/style/main.css`) and commit the resulting CSS.
- Custom webfont: Clear Sans (`game/style/fonts/`)
- Browser polyfills included directly as separate files: `bind_polyfill.js`, `classlist_polyfill.js`, `animframe_polyfill.js` — needed for older browser support, don't remove

## Deployment

- Packaged as a Docker image (`Dockerfile`) using `public.ecr.aws/nginx/nginx:alpine` as base
- Container serves the static `game/` directory via nginx on port 80
- Includes a Docker `HEALTHCHECK` hitting `http://localhost/`
- Intended target: Amazon ECS

## Common Commands

Build and run the container locally:
```bash
docker build -t 2048 .
docker run -p 8080:80 2048
```

Serve locally without Docker (any static file server works, e.g.):
```bash
python3 -m http.server 8080 --directory game
```

There are no test suites, linters, or CI configs in this repo.
