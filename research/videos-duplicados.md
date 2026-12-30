# Videos duplicados
Fecha: 2026-12-29
## Preguntas
- ¿Cómo encontrar el mismo video con otro nombre, resolución o códec gastando poco en un HDD?
- ¿Hacerlo propio o usar algo existente? ¿Cómo se integra?
## Fuentes (link + hallazgo en 1–2 líneas c/u)
- [Video Duplicate Finder](https://github.com/0x90d/videoduplicatefinder): CLI con salida JSON, caché entre escaneos, un archivo a la vez. AGPL-3.0. Su web no tiene API documentada.
- [v4.2.1](https://github.com/0x90d/videoduplicatefinder/releases/tag/v4.2.1): binario de Linux de 14.7 MB. Corrige errores de la 4.2.0.
- [Similario](https://github.com/qarmin/similario): hash 3D-DCT, el motor nuevo de Czkawka. Sin versiones publicadas.
- [Counteracting temporal attacks in VCD](https://arxiv.org/abs/2501.11171) (2025): elegir frames por cambios de escena. Lee más que unos pocos frames fijos.
- [Logic Gate Networks for VCD](https://arxiv.org/abs/2604.21694) (2026): comparación muy rápida, pero hay que entrenar un modelo.
## Opciones (pros / contras)
- `vdf-cli` en el mismo contenedor: ya resuelto y pequeño / dependencia externa.
- Contenedor `vdf-web` aparte: sin código / otra interfaz y no comparte datos.
- Motor propio (duración + hash de frames): control total / mucho más trabajo y pruebas.
## Decisión y por qué
`vdf-cli` como programa aparte. Probado con videos de muestra: agrupa un 720p con su copia a 360p y no mezcla los distintos.
Sin libicu no arranca: hay que definir `DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1`. Clips recortados quedan fuera por ahora.
IA opcional (DINOv2, solo CPU) con umbral 92: encontró copias espejadas, con otro color y recortadas al 80 %, sin mezclar 5 videos sintéticos distintos. Falta medirla con videos reales.
