# Código dinámico: UI que Lander dicta en voz

Objetivo: Lander dicta un código corto en voz, el llamante abre
`joblanders.ai/u/<codigo>` en su móvil durante la llamada, rellena lo que haga
falta (nombre, email, subir un archivo) y Lander ve lo que metió. Sin Twilio,
sin WhatsApp, sin SMS. Solo la web del dashboard que ya despliegas.

Es el patrón "Call Companion" (voz + pantalla en el mismo momento) montado sobre
tu stack LiveKit + Claude, no sobre Pipecat. No usamos el repo de adgapar: es
otro framework de voz y reescribir Lander no compensa. Robamos solo la idea.

## El flujo, paso a paso

1. El llamante pide algo que va mejor por pantalla (dar su email, subir el DNI).
2. Lander llama a la tool `abrir_ui(paso)`.
3. El dashboard crea una fila con un código de 4 dígitos y devuelve el código.
4. Lander lo dice en voz: "Entra en joblanders punto a i, y pon el código 48 21".
5. El llamante abre `joblanders.ai/u/4821`. La página pinta los campos del paso.
6. El llamante rellena. La página guarda en Supabase (estado = hecho, datos).
7. Lander llama a `comprobar_ui(codigo)` cuando el llamante dice "ya está".
8. Lee los datos, confirma en voz ("vale, te he apuntado como Laura") y sigue.

El código es la única llave. No va el teléfono ni el nombre en la URL: eso queda
en logs y se puede manipular. La fila en Supabase guarda quién es.

## Las 4 piezas

### 1. Tabla en Supabase: `lander_ui_sesiones`

| columna     | tipo        | para qué                                  |
|-------------|-------------|-------------------------------------------|
| codigo      | text (PK)   | 4 dígitos, la llave del enlace            |
| numero9     | text        | últimos 9 del llamante (mismo `last9`)    |
| paso        | text        | qué pintar: "email" \| "dni" \| ...        |
| estado      | text        | "abierto" \| "hecho"                        |
| datos       | jsonb       | lo que metió (nombre, email, url_archivo) |
| creado      | timestamptz | para que caduque (p.ej. 15 min)           |

Caduca sola: una fila "abierta" de hace más de 15 min no vale. Un código de 4
dígitos es cómodo de dictar pero adivinable, así que la vida corta + que caduque
al usarse es lo que lo protege. Si quieres más seguro, 6 dígitos.

### 2. Página pública: `app/u/[codigo]/page.tsx`

Ruta nueva, fuera de los grupos con login. Lee el código, mira la fila, y según
`paso` pinta los campos. Empieza con campos fijos por paso, no generados.

- Carga: busca la fila por `codigo`. Si no existe o caducó, "enlace no válido".
- Pinta el formulario del paso (ej. `email` -> un campo email + botón enviar).
- Al enviar: guarda en `datos`, pone `estado = "hecho"`, enseña "¡listo!".
- Subir archivo: a Supabase Storage, guarda la URL en `datos.url_archivo`.

Estilo Orbio (tokens del prep pack), para que no desentone con lo demás:

```css
:root{
  --paper:#FBFAF7; --ink:#111114; --grey:#55555d; --hair:#d9d6cf;
  --magenta:#FF009B; --magenta-deep:#C8007C;
  --mono:"JetBrains Mono",ui-monospace,Menlo,monospace;
}
/* Fuentes: Archivo (texto) + JetBrains Mono (etiquetas/código). */
```

Fondo papel, tinta casi negra, acento magenta en el botón y el foco, bordes
finos. Una columna, grande, para móvil. Nada de menús ni login.

### 3. API para crear el código: `app/api/lander/ui/route.ts`

Mismo molde que `app/api/lander/cita/route.ts`:
- `Authorization: Bearer <LANDER_AGENT_TOKEN>` (ya existe ese secreto).
- `fetchCache = 'force-no-store'` (Next cachea fetch de supabase-js; sin esto lee
  copias viejas, pasó el 2026-11-18 con el cron de citas).
- Recibe `{ dialed, paso }`. Genera un código libre, inserta la fila, devuelve
  `{ ok: true, codigo: "4821" }`.

Opcional: un segundo endpoint `GET /api/lander/ui?codigo=4821` para leer el
estado, o que Lander lea Supabase directo (ya tiene credenciales en prod).

### 4. Tools en Lander (`agent.py`)

Dos, al lado de `mandar_enlace_cita`:

- `abrir_ui(paso)`: llama al API con `dialed` (ya lo tienes en el bundle),
  recibe el código, lo devuelve para que Lander lo diga. El docstring le manda
  dictar los dígitos de dos en dos y repetirlos.
- `comprobar_ui(codigo)`: lee el estado. Si `hecho`, devuelve `datos` para que
  Lander confirme en voz. Si `abierto`, dice "parece que aún no lo has enviado".

Patrón idéntico al de cita: `asyncio.to_thread` + urllib POST, nunca lanza,
devuelve `{"say": ...}` cuando algo falla para que Lander lo lea.

## El MVP mínimo (lo que demuestra el efecto)

Un solo paso: **email**. Lander dice el código, el llamante abre la página,
escribe su email, Lander confirma que lo recibió. Con eso ya tienes voz +
pantalla sincronizadas. Subir archivo y más pasos se añaden luego sin cambiar la
arquitectura.

## Decisiones abiertas (tú)

1. ¿Página en el dashboard (`joblanders-dashboard`, Next) o en el sitio
   `landeros-site`? El dashboard ya tiene Supabase, API de Lander y el token, así
   que ahí es menos trabajo. Pero la URL bonita es `joblanders.ai`, que es el
   otro repo. Hay que decidir dónde vive `/u/<codigo>`.
2. ¿Lander lee Supabase directo para `comprobar_ui`, o pasa siempre por el API?
3. Código de 4 o 6 dígitos.
4. Pasos que quieres de salida: email, nombre, subir DNI/CV, ¿algo más?
