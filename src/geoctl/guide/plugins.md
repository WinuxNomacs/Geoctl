# Plugins and the splat node

## Plugins

`geoctl plugin install <id>` installs a plugin from WebODM's plugin index, or updates one. It makes a backup first and **restarts
WebODM** at the end, so it refuses while something is processing. Tell the user about the restart.

- `geoctl check` lists newer versions of installed plugins for Docker installs, and `geoctl upgrade` applies them. For the native apps,
  WebODM's own page shows them: Administration > Plugins > Install Plugins.
- From a file: `geoctl plugin install <file.zip> --sha256 <hash>`. A plugin runs with all of WebODM's rights. Install a zip only
  when the user trusts where it came from, and use the hash its author published.
- `needs_newer_webodm`: upgrade WebODM first, if the user wants that.
- "In place, but WebODM cannot load it": the plugin does not work here, and the message has the reason. A restart will not help. Tell the user,
  who can report it to the plugin's author.

## SplatMe's splat node (Docker installs)

SplatMe is a plugin that makes Gaussian splats. It trains them on a separate node, which needs an NVIDIA GPU that Docker can use.

```
geoctl plugin install splatme
geoctl splatnode install
geoctl splatnode status
```

- The node's image is large (several gigabytes), and it needs bash: on Windows, Git Bash or WSL.
- `geoctl start` and `geoctl stop` start and stop the node with WebODM. Training counts as processing, so `stop` refuses during it.
- `geoctl splatnode connect` joins a node that WebODM does not reach. `geoctl splatnode upgrade` updates it.
- The node's token is a password. Geoctl hides it: do not look for it in the node's `.env`.
- `no_gpu`: this machine cannot run the node. A node on another machine can serve this WebODM: see SplatMe's documentation.
