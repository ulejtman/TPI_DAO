from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Protocol
from src.dominio.reglas import exigir


def dinero(centavos):
    signo = "−" if centavos < 0 else ""
    numero = abs(int(centavos))
    return f"{signo}$ {numero // 100:,}".replace(",", ".") + f",{numero % 100:02d}"


@dataclass(frozen=True)
class FiltrosReporte:
    desde: date | None = None
    hasta: date | None = None
    local_id: int | None = None
    categoria_id: int | None = None
    medio: str | None = None
    motivo: str | None = None

    def aplicar(self, qs, fecha="fecha", local="caja__local_id", categoria=None):
        datos = {}
        if self.desde:
            datos[fecha + "__date__gte"] = self.desde
        if self.hasta:
            datos[fecha + "__date__lte"] = self.hasta
        if self.local_id:
            datos[local] = self.local_id
        if self.categoria_id and categoria:
            datos[categoria] = self.categoria_id
        return qs.filter(**datos)


def barras(titulo, items, formato=str):
    """Prepara un gráfico de barras horizontal: cada barra es proporcional al mayor valor absoluto."""
    maximo = max((abs(v) for _, v in items), default=0)
    return {"titulo": titulo, "barras": [{"etiqueta": e, "valor": formato(v), "negativo": v < 0,
        "porcentaje": round(abs(v) * 100 / maximo) if maximo else 0} for e, v in items]}


class EstrategiaReporte(Protocol):
    def generar(self, datos, filtros: FiltrosReporte) -> dict: ...


class ReporteIngresos:
    def generar(self, datos, filtros: FiltrosReporte):
        grupos = defaultdict(lambda: [0, 0])
        ventas = filtros.aplicar(datos.listar("Venta"))
        devoluciones = filtros.aplicar(datos.listar("Devolucion"), local="venta__caja__local_id")
        if filtros.medio:
            ventas, devoluciones = ventas.filter(medio=filtros.medio), devoluciones.filter(venta__medio=filtros.medio)
        for venta in ventas.select_related("caja__local", "comprobante"):
            grupos[(str(venta.caja.local), venta.get_medio_display())][0] += venta.comprobante.total_centavos
        for d in devoluciones.select_related("venta__caja__local", "comprobante"):
            grupos[(str(d.venta.caja.local), d.venta.get_medio_display())][1] += d.comprobante.total_centavos
        return {"titulo": "Ventas e ingresos", "columnas": ["Local", "Medio", "Ventas brutas", "Reintegros", "Neto"],
            "filas": [[*k, dinero(v[0]), dinero(v[1]), dinero(v[0]-v[1])] for k,v in sorted(grupos.items())],
            "nota": "Cada operación se imputa a su fecha. Los ingresos y retiros manuales de caja no son ventas.",
            "grafico": barras("Ingreso neto por local", self.neto_por_local(grupos), dinero),
            "totales": {"bruto": sum(v[0] for v in grupos.values()), "reintegros": sum(v[1] for v in grupos.values()),
                "neto": sum(v[0]-v[1] for v in grupos.values())}}

    @staticmethod
    def neto_por_local(grupos):
        locales = defaultdict(int)
        for (local, _), (bruto, reintegros) in grupos.items():
            locales[local] += bruto - reintegros
        return sorted(locales.items(), key=lambda par: -par[1])


class ReporteMargen:
    def generar(self, datos, filtros: FiltrosReporte):
        grupos = {}
        ventas = filtros.aplicar(datos.listar("DetalleVenta"), fecha="venta__fecha", local="venta__caja__local_id",
            categoria="producto__categoria_id")
        devoluciones = filtros.aplicar(datos.listar("DetalleDevolucion"), fecha="devolucion__fecha",
            local="devolucion__venta__caja__local_id", categoria="detalle_venta__producto__categoria_id")

        def grupo(d):
            return grupos.setdefault(d.producto_id, {"producto": str(d.producto), "vendidas": 0,
                "devueltas": 0, "ingreso": 0, "costo": 0, "merma": 0})
        for d in ventas.select_related("producto"):
            g = grupo(d)
            g["vendidas"] += d.cantidad
            g["ingreso"] += d.cantidad*d.precio_centavos
            g["costo"] += d.cantidad*d.costo_centavos
        for r in devoluciones.select_related("detalle_venta__producto"):
            d = r.detalle_venta
            g = grupo(d)
            g["devueltas"] += r.cantidad
            g["ingreso"] -= r.cantidad*d.precio_centavos
            # Solo los productos aptos recuperan costo como existencia vendible.
            if r.apto:
                g["costo"] -= r.cantidad*d.costo_centavos
            else:
                g["merma"] += r.cantidad*d.costo_centavos
        ordenados = sorted(grupos.values(), key=lambda g: (-(g["vendidas"]-g["devueltas"]), g["producto"]))
        return {"titulo": "Productos y margen estimado", "columnas": ["Producto", "Vendidas", "Devueltas", "Unidades netas", "Ingreso neto", "Costo consumido", "Margen", "Merma devolución"],
            "filas": [[g["producto"], g["vendidas"], g["devueltas"], g["vendidas"]-g["devueltas"],
                dinero(g["ingreso"]), dinero(g["costo"]), dinero(g["ingreso"]-g["costo"]), dinero(g["merma"])] for g in ordenados],
            "grafico": barras("Productos más vendidos (unidades netas)",
                [(g["producto"], g["vendidas"]-g["devueltas"]) for g in ordenados[:8]]),
            "nota": "Costo histórico congelado al vender. Las devoluciones no aptas no recuperan costo. No incluye gastos operativos ni mermas logísticas.",
            "totales": {"margen": sum(g["ingreso"]-g["costo"] for g in ordenados)}}


class ReporteExistencias:
    def generar(self, datos, filtros: FiltrosReporte):
        qs = datos.listar("ItemInventario")
        if filtros.local_id:
            qs = qs.filter(ubicacion_id=filtros.local_id)
        if filtros.categoria_id:
            qs = qs.filter(producto__categoria_id=filtros.categoria_id)
        pendientes = defaultdict(int)
        for b in datos.listar("Bulto", remito__isnull=False).select_related("remito__orden", "detalle_orden"):
            if b.estado in {"EN_TRANSITO", "RECIBIDO", "RECHAZADO", "EN_DEVOLUCION_AL_CD"} or (b.estado == "VERIFICADO" and not b.remito.fecha_cierre):
                pendientes[(b.detalle_orden.producto_id, b.remito.orden.destino_id)] += b.cantidad
        filas = []
        for i in qs.select_related("producto", "ubicacion").order_by("ubicacion__nombre", "producto__nombre"):
            filas.append([str(i.ubicacion), str(i.producto), i.existencia, i.reservado, i.disponible,
                pendientes[(i.producto_id, i.ubicacion_id)], i.minimo, "En mínimo" if i.disponible <= i.minimo else "Normal"])
        return {"titulo": "Existencias y stock mínimo", "columnas": ["Ubicación", "Producto", "Existencia contable", "Reservado", "Disponible", "Pendiente de ingreso", "Mínimo", "Situación"],
            "filas": filas, "nota": "Foto actual: no aplica el período. El tránsito sigue contabilizado y reservado en el CD hasta el cierre del remito.", "totales": {}}


class ReporteRechazos:
    def generar(self, datos, filtros: FiltrosReporte):
        eventos = filtros.aplicar(datos.listar("EventoEstado", ambito="BULTO", estado="RECHAZADO"),
            local="bulto__detalle_orden__orden__destino_id", categoria="bulto__detalle_orden__producto__categoria_id")
        mermas = filtros.aplicar(datos.listar("Merma", bulto__isnull=False), local="ubicacion_id", categoria="producto__categoria_id")
        if filtros.motivo:
            eventos, mermas = eventos.filter(bulto__motivo_rechazo=filtros.motivo), mermas.filter(bulto__motivo_rechazo=filtros.motivo)
        filas = []
        unidades = perdidas = 0
        for e in eventos.select_related("bulto__detalle_orden__orden__destino", "bulto__detalle_orden__producto"):
            b = e.bulto
            unidades += b.cantidad
            filas.append(["Rechazo", e.fecha, b.pk, str(b.detalle_orden.orden.destino), str(b.producto), b.get_motivo_rechazo_display(), b.cantidad])
        for m in mermas.select_related("bulto", "producto", "ubicacion"):
            perdidas += m.cantidad
            filas.append(["Merma confirmada", m.fecha, m.bulto_id, str(m.ubicacion), str(m.producto), m.bulto.get_motivo_rechazo_display(), m.cantidad])
        return {"titulo": "Rechazos y mermas logísticas", "columnas": ["Registro", "Fecha", "Bulto", "Destino", "Producto", "Motivo", "Cantidad"],
            "filas": sorted(filas, key=lambda r: r[1], reverse=True),
            "nota": "Un rechazo no equivale a una pérdida. Las mermas aparecen solo cuando el CD confirma la baja. No incluye devoluciones comerciales.",
            "totales": {"bultos_rechazados": eventos.count(), "unidades_rechazadas": unidades, "unidades_merma": perdidas}}


ESTRATEGIAS_REPORTES = {
    "ingresos": ReporteIngresos(),
    "margen": ReporteMargen(),
    "existencias": ReporteExistencias(),
    "rechazos": ReporteRechazos(),
}


class Reportes:
    def __init__(self, datos, operaciones, estrategias=None):
        self.db, self.ops = datos, operaciones
        self.estrategias = dict(ESTRATEGIAS_REPORTES if estrategias is None else estrategias)

    def generar(self, usuario, tipo, desde=None, hasta=None, local_id=None, categoria_id=None, medio=None, motivo=None):
        self.ops.acceso(usuario, {"ADMIN_CD", "ADMIN_MINORISTA"})
        exigir(tipo in self.estrategias, "Reporte inexistente.")
        exigir(not (desde and hasta) or desde <= hasta, "El inicio debe ser anterior al fin.")
        if usuario.rol != "ADMIN_CD":
            exigir(local_id is None or local_id == usuario.ubicacion_id, "No puede consultar otro local.")
            local_id = usuario.ubicacion_id
        filtros = FiltrosReporte(desde, hasta, local_id, categoria_id, medio, motivo)
        return self.estrategias[tipo].generar(self.db, filtros)
