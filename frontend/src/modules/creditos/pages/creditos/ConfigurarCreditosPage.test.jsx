import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ConfigurarCreditosPage from "./ConfigurarCreditosPage";
import { creditos } from "../../../../api/creditos";
import { useAuthStore } from "../../../../context/authStore";

vi.mock("../../../../api/creditos", () => ({
  creditos: {
    ppCatalogo: vi.fn(), ppFamilias: vi.fn(), ppCrear: vi.fn(), ppGuardarConfig: vi.fn(),
    ppEstado: vi.fn(), ppPublicar: vi.fn(), ppReactivar: vi.fn(), ppPublicarDirecto: vi.fn(), ppBorrar: vi.fn(), ppPreview: vi.fn(),
    ppSimListar: vi.fn(), ppSimGuardar: vi.fn(), ppSimBorrar: vi.fn(), ppRaw: vi.fn(),
    ppVersiones: vi.fn(), impuestos: vi.fn(), indices: vi.fn(), ctoSegmentos: vi.fn(),
    editarDisponibilidad: vi.fn(), editarRequisitos: vi.fn(),
  },
}));

const CFG = {
  sistema: "FRANCES", modalidad: "FIJA", tna: 52, baseDias: "ACT/365", frecuencia: "MENSUAL",
  montoMin: 100000, montoMax: 5000000, plazoMin: 6, plazoMax: 60, graciaCapital: 0,
  cargoOtorg: 2, moraTNA: 120, tnaNegociable: false, tnaMin: 0, tnaMax: 0,
};

const comp = (codigo, nombre, extra = {}) => ({
  codigo, nombre, categoria: "CORE", multiple: false, requerido: true, orden: 1, activo: true,
  config: {}, ...extra,
});

const BORRADOR = {
  id: "p1", nombre: "Préstamo Personal", codigo: "CP-1", grupo: "LENDING", familia: "PERSONALES",
  version: 1, estado: "BORRADOR", publicadas: [], cfg: { ...CFG }, vigentePortal: null,
  componentes: [
    comp("TERM_AMOUNT", "Montos y plazos", { orden: 1 }),
    comp("INTEREST", "Interés", { orden: 2 }),
    comp("REPAYMENT_SCHEDULE", "Cronograma", { orden: 3, config: { diaPago: 5, primerVencimientoDias: 30, ajusteFinDeSemana: "SIGUIENTE_HABIL", tipoCuota: "VENCIDA" } }),
    comp("AVAILABILITY", "Disponibilidad", { orden: 4, requerido: false, activo: true, config: { canales: ["SUCURSAL"], segmentos: [] } }),
    comp("TAX", "Impuestos", { orden: 5, requerido: false, multiple: true, activo: false, config: { items: [] } }),
    comp("REQUIREMENTS", "Documentación y datos", { orden: 6, categoria: "Originación", requerido: false, activo: false,
                                                    config: { documentos: [], campos: [] } }),
  ],
};
const PUBLICADO = { ...BORRADOR, id: "p2", nombre: "Personal Publicado", codigo: "CP-2", estado: "PUBLICADO", publicadas: [1], vigentePortal: 1 };

// El cronograma del backend cierra: Σ capital = monto y saldo final 0 (si no, el builder bloquea publicar).
const PREVIEW = {
  rows: [
    { numero_cuota: 1, fecha_vencimiento: "2026-04-05", saldo_inicial: 1200000, capital: 600000, interes: 52000, cargos: 1000, total: 653000, saldo_final: 600000 },
    { numero_cuota: 2, fecha_vencimiento: "2026-05-05", saldo_inicial: 600000, capital: 600000, interes: 26000, cargos: 1000, total: 627000, saldo_final: 0 },
  ],
  resumen: { totalCuotas: 1280000, totalInteres: 78000, totalCargos: 2000, tea: 66, cft: 71 },
};

const sesion = (acciones) =>
  useAuthStore.setState({ token: "tok", user: { username: "ana" },
    permissions: { modules: ["creditos"], actions: { creditos: acciones } } });

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  localStorage.clear();
  sesion(["creditos:read", "creditos:write"]);
  creditos.ppCatalogo.mockResolvedValue({ items: [BORRADOR, PUBLICADO], permisos: { edita: true, aprueba: true }, usuario: "ana" });
  creditos.ppFamilias.mockResolvedValue({ items: [{ id: "f1", grupo: "LENDING", nombre: "PERSONALES" }] });
  creditos.impuestos.mockResolvedValue({ items: [{ codigo: "IVA", nombre: "IVA", base: "INTERES", alicuota: 21 }] });
  creditos.indices.mockResolvedValue({ items: [{ codigo: "BADLAR", nombre: "Badlar", valor: 45 }] });
  creditos.ctoSegmentos.mockResolvedValue({ segmentos: ["AGENTE_PUBLICO"], canales: ["SUCURSAL", "WEB"] });
  creditos.ppPreview.mockResolvedValue(PREVIEW);
  creditos.ppSimListar.mockResolvedValue({ items: [] });
  creditos.ppGuardarConfig.mockResolvedValue(BORRADOR);
  creditos.ppPublicarDirecto.mockResolvedValue({ producto: { ...BORRADOR, estado: "PUBLICADO" }, needs_approval: false });
  creditos.ppCrear.mockResolvedValue({ ...BORRADOR, id: "p3", nombre: "Nueva" });
  creditos.ppVersiones.mockResolvedValue({ items: [
    { version: 1, cfg: { ...CFG }, componentes: BORRADOR.componentes },
    { version: 2, cfg: { ...CFG, tna: 60 }, componentes: BORRADOR.componentes },
  ] });
  creditos.ppRaw.mockResolvedValue({ id: "p1", cfg: CFG });
});

const abrirLinea = async (u, nombre = "Préstamo Personal") => u.click(await screen.findByText(nombre));

describe("Configurar Créditos · catálogo", () => {
  it("arranca en tarjetas, con los datos de cada línea y las que no se ofrecen marcadas", async () => {
    render(<ConfigurarCreditosPage />);
    expect(await screen.findByRole("heading", { name: "Préstamo Personal" })).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    const tarjeta = screen.getByRole("heading", { name: "Préstamo Personal" }).closest("div.border");
    expect(within(tarjeta).getByText("Borrador")).toBeInTheDocument();
    expect(within(tarjeta).getByText("no ofrecido")).toBeInTheDocument();
    expect(within(tarjeta).getByText("FRANCES")).toBeInTheDocument();
    expect(within(tarjeta).getByText("52%")).toBeInTheDocument();
  });

  it("se cambia a la vista en línea y la elección se recuerda", async () => {
    const u = userEvent.setup();
    const { unmount } = render(<ConfigurarCreditosPage />);
    await screen.findByRole("heading", { name: "Préstamo Personal" });

    await u.click(screen.getByRole("button", { name: /En línea/ }));
    const tabla = screen.getByRole("table");
    expect(within(tabla).getByText("Borrador")).toBeInTheDocument();
    expect(within(tabla).getByText("Publicado")).toBeInTheDocument();
    expect(within(tabla).getByText("no ofrecido")).toBeInTheDocument();
    expect(localStorage.getItem("creditos_cfg_vista")).toBe("lista");

    unmount();
    render(<ConfigurarCreditosPage />);
    expect(await screen.findByRole("table")).toBeInTheDocument();     // vuelve como la dejó
  });

  it("cada línea tiene su menú de acciones, según estado y permisos", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await screen.findByRole("heading", { name: "Préstamo Personal" });

    await u.click(screen.getByRole("button", { name: "Acciones de Préstamo Personal" }));
    let menu = screen.getByRole("menu");
    expect(within(menu).getByRole("menuitem", { name: "Continuar edición" })).toBeInTheDocument();
    expect(within(menu).getByRole("menuitem", { name: "Borrar línea" })).toBeInTheDocument();
    expect(within(menu).queryByRole("menuitem", { name: "Retirar línea" })).toBeNull();   // no está publicada

    await u.keyboard("{Escape}");
    await u.click(screen.getByRole("button", { name: "Acciones de Personal Publicado" }));
    menu = screen.getByRole("menu");
    expect(within(menu).getByRole("menuitem", { name: "Retirar línea" })).toBeInTheDocument();
    expect(within(menu).queryByRole("menuitem", { name: /Borrar/ })).toBeNull();          // publicada: no se borra
  });

  it("desde el menú se retira una línea publicada, con confirmación", async () => {
    const u = userEvent.setup();
    creditos.ppEstado.mockResolvedValue({ ...PUBLICADO, estado: "RETIRADO" });
    render(<ConfigurarCreditosPage />);
    await screen.findByRole("heading", { name: "Personal Publicado" });

    await u.click(screen.getByRole("button", { name: "Acciones de Personal Publicado" }));
    await u.click(screen.getByRole("menuitem", { name: "Retirar línea" }));
    const dialogo = await screen.findByRole("dialog", { name: "Retirar línea" });
    await u.click(within(dialogo).getByRole("button", { name: "Retirar" }));
    await waitFor(() => expect(creditos.ppEstado).toHaveBeenCalledWith("p2", "retirar"));
  });

  it("sólo lectura: las tarjetas no ofrecen acciones que modifiquen", async () => {
    const u = userEvent.setup();
    sesion(["creditos:read"]);
    creditos.ppCatalogo.mockResolvedValue({ items: [BORRADOR, PUBLICADO], permisos: { edita: false, aprueba: false }, usuario: "ana" });
    render(<ConfigurarCreditosPage />);
    await screen.findByRole("heading", { name: "Préstamo Personal" });

    await u.click(screen.getByRole("button", { name: "Acciones de Préstamo Personal" }));
    const menu = screen.getByRole("menu");
    expect(within(menu).getAllByRole("menuitem").map((b) => b.textContent)).toEqual(["Abrir"]);
  });

  it("filtra por estado", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await screen.findByText("Préstamo Personal");

    await u.selectOptions(screen.getByLabelText("Estado"), "PUBLICADO");
    expect(screen.queryByText("Préstamo Personal")).toBeNull();
    expect(screen.getByText("Personal Publicado")).toBeInTheDocument();
  });

  it("crea una línea nueva eligiendo copiar o derivar", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await screen.findByText("Préstamo Personal");

    await u.click(screen.getByRole("button", { name: /Nueva línea/ }));
    const modal = await screen.findByRole("dialog", { name: "Nueva línea de crédito" });
    await u.type(within(modal).getByLabelText("Nombre"), "Personal 2027");
    await u.selectOptions(within(modal).getByLabelText("Basar en"), "p1");
    await u.click(within(modal).getByRole("radio", { checked: false }));   // derivar (hereda)
    await u.click(within(modal).getByRole("button", { name: "Crear y diseñar" }));

    await waitFor(() => expect(creditos.ppCrear).toHaveBeenCalledWith(
      expect.objectContaining({ nombre: "Personal 2027", padre_id: "p1" }), "Crear una línea de crédito"));
  });

  it("en sólo lectura no se crean líneas", async () => {
    sesion(["creditos:read"]);
    render(<ConfigurarCreditosPage />);
    await screen.findByText("Préstamo Personal");
    expect(screen.queryByRole("button", { name: /Nueva línea/ })).toBeNull();
  });
});

describe("Configurar Créditos · builder", () => {
  it("abre la línea con sus componentes y las tasas calculadas por el backend", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    expect(await screen.findByRole("heading", { name: "Préstamo Personal" })).toBeInTheDocument();
    // El nombre está en la paleta y como título del editor abierto.
    expect(screen.getAllByText("Montos y plazos").length).toBe(2);
    await waitFor(() => expect(creditos.ppPreview).toHaveBeenCalled());
    expect(await screen.findByText("66.00%")).toBeInTheDocument();   // TEA del backend
    expect(screen.getByText("71.00%")).toBeInTheDocument();          // CFT
  });

  it("editar una condición del componente de interés recalcula", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    await u.click(await screen.findByText("Interés"));
    const tna = screen.getByLabelText("Tasa nominal anual (%)");
    await u.clear(tna);
    await u.type(tna, "70");
    await waitFor(() => expect(creditos.ppPreview).toHaveBeenLastCalledWith(expect.objectContaining({ tna: 70 })));
  });

  it("marca los errores de validación del componente", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    const montoMin = await screen.findByLabelText("Monto mínimo");
    await u.clear(montoMin);
    await u.type(montoMin, "9000000");                            // mayor que el máximo
    expect(await screen.findByText(/Monto mínimo > máximo/)).toBeInTheDocument();
  });

  it("guarda el borrador con la configuración completa", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    await u.click(await screen.findByRole("button", { name: /Guardar y seguir después/ }));
    await waitFor(() => expect(creditos.ppGuardarConfig).toHaveBeenCalledWith("p1", expect.objectContaining({
      sistema: "FRANCES", componentes: expect.any(Array),
    }), "Editar la línea de crédito Préstamo Personal (CP-1)"));     // texto del modal del doble factor
    expect(await screen.findByText("Borrador guardado.")).toBeInTheDocument();
  });

  it("publicar avisa cuando queda pendiente el cuatro-ojos", async () => {
    creditos.ppPublicarDirecto.mockResolvedValue({ needs_approval: true });
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    // El botón se habilita recién cuando el cronograma del backend valida (Σ capital, saldo 0).
    await screen.findByText("66.00%");
    await waitFor(() => expect(screen.getByRole("button", { name: "Publicar" })).toBeEnabled());
    await u.click(screen.getByRole("button", { name: "Publicar" }));
    expect(await screen.findByText(/requiere la aprobación de otra persona/)).toBeInTheDocument();
    // El modal del doble factor dice qué se publica (también al guardar el borrador antes de publicar).
    expect(creditos.ppGuardarConfig).toHaveBeenCalledWith("p1", expect.any(Object), "Publicar la línea de crédito Préstamo Personal (CP-1)");
    expect(creditos.ppPublicarDirecto).toHaveBeenCalledWith("p1", "Publicar la línea de crédito Préstamo Personal (CP-1)");
  });

  it("con cuatro-ojos, el botón manda a revisión por /estado: sin código si no hay cambios sin guardar", async () => {
    creditos.ppCatalogo.mockResolvedValue({ items: [BORRADOR, PUBLICADO], permisos: { edita: true, aprueba: true },
                                            usuario: "ana", cuatroOjos: true });
    creditos.ppEstado.mockResolvedValue({ ...BORRADOR, estado: "EN_REVISION" });
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    await screen.findByText("66.00%");
    await waitFor(() => expect(screen.getByRole("button", { name: "Enviar a revisión" })).toBeEnabled());
    expect(screen.queryByRole("button", { name: "Publicar" })).not.toBeInTheDocument();
    await u.click(screen.getByRole("button", { name: "Enviar a revisión" }));
    expect(await screen.findByText(/requiere la aprobación de otra persona/)).toBeInTheDocument();
    expect(creditos.ppEstado).toHaveBeenCalledWith("p1", "revisar");
    expect(creditos.ppGuardarConfig).not.toHaveBeenCalled();     // nada que guardar: no pide el código
    expect(creditos.ppPublicarDirecto).not.toHaveBeenCalled();   // el código lo pide la publicación final
  });

  it("con cuatro-ojos y cambios sin guardar, guardar es editar la línea (con su texto) y después revisión", async () => {
    creditos.ppCatalogo.mockResolvedValue({ items: [BORRADOR, PUBLICADO], permisos: { edita: true, aprueba: true },
                                            usuario: "ana", cuatroOjos: true });
    creditos.ppEstado.mockResolvedValue({ ...BORRADOR, estado: "EN_REVISION" });
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);
    await screen.findByText("66.00%");

    await u.click(await screen.findByText("Interés"));
    const tna = screen.getByLabelText("Tasa nominal anual (%)");
    await u.clear(tna);
    await u.type(tna, "70");
    await waitFor(() => expect(screen.getByRole("button", { name: "Enviar a revisión" })).toBeEnabled());
    await u.click(screen.getByRole("button", { name: "Enviar a revisión" }));
    await waitFor(() => expect(creditos.ppEstado).toHaveBeenCalledWith("p1", "revisar"));
    expect(creditos.ppGuardarConfig).toHaveBeenCalledWith("p1", expect.objectContaining({ tna: 70 }),
                                                          "Editar la línea de crédito Préstamo Personal (CP-1)");
    expect(creditos.ppGuardarConfig.mock.invocationCallOrder[0]).toBeLessThan(creditos.ppEstado.mock.invocationCallOrder[0]);
    expect(creditos.ppPublicarDirecto).not.toHaveBeenCalled();
  });

  it("reactivar una línea retirada va por su ruta con el texto del modal", async () => {
    const RETIRADO = { ...PUBLICADO, estado: "RETIRADO" };
    creditos.ppCatalogo.mockResolvedValue({ items: [BORRADOR, RETIRADO], permisos: { edita: true, aprueba: true }, usuario: "ana" });
    creditos.ppReactivar.mockResolvedValue({ ...PUBLICADO });
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u, "Personal Publicado");

    await u.click(await screen.findByRole("button", { name: "Reactivar" }));
    await waitFor(() => expect(creditos.ppReactivar).toHaveBeenCalledWith(
      "p2", "Reactivar la línea de crédito Personal Publicado (CP-2)"));
    expect(creditos.ppEstado).not.toHaveBeenCalled();
  });

  it("borrar una línea manda el texto del modal del doble factor", async () => {
    const u = userEvent.setup();
    creditos.ppBorrar.mockResolvedValue({ ok: true, borro: "producto" });
    render(<ConfigurarCreditosPage />);
    await screen.findByRole("heading", { name: "Préstamo Personal" });

    await u.click(screen.getByRole("button", { name: "Acciones de Préstamo Personal" }));
    await u.click(screen.getByRole("menuitem", { name: "Borrar línea" }));
    const dialogo = await screen.findByRole("dialog", { name: "Descartar la línea" });
    await u.click(within(dialogo).getByRole("button", { name: "Borrar" }));
    await waitFor(() => expect(creditos.ppBorrar).toHaveBeenCalledWith("p1", "Borrar la línea de crédito Préstamo Personal (CP-1)"));
  });

  it("una línea publicada se duplica como préstamo independiente", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u, "Personal Publicado");

    await u.click(await screen.findByRole("button", { name: /Duplicar/ }));
    const modal = await screen.findByRole("dialog", { name: /Duplicar como préstamo nuevo/ });
    await u.click(within(modal).getByRole("button", { name: "Crear copia" }));
    await waitFor(() => expect(creditos.ppCrear).toHaveBeenCalledWith(
      expect.objectContaining({ copiar_de: "p2", nombre: "Personal Publicado — copia" }), "Crear una línea de crédito"));
  });

  it("retirar una línea publicada pide confirmación", async () => {
    creditos.ppEstado.mockResolvedValue({ ...PUBLICADO, estado: "RETIRADO" });
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u, "Personal Publicado");

    await u.click(await screen.findByRole("button", { name: "Retirar línea" }));
    const dialogo = await screen.findByRole("dialog", { name: "Retirar línea" });
    expect(creditos.ppEstado).not.toHaveBeenCalled();
    await u.click(within(dialogo).getByRole("button", { name: "Retirar" }));
    await waitFor(() => expect(creditos.ppEstado).toHaveBeenCalledWith("p2", "retirar"));
  });

  it("la disponibilidad se puede guardar aunque la línea esté publicada", async () => {
    creditos.editarDisponibilidad.mockResolvedValue(PUBLICADO);
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u, "Personal Publicado");

    await u.click(await screen.findByText("Disponibilidad"));
    await u.click(screen.getByRole("button", { name: "WEB" }));
    await u.click(screen.getByRole("button", { name: "Guardar disponibilidad" }));

    await waitFor(() => expect(creditos.editarDisponibilidad).toHaveBeenCalledWith("p2",
      expect.objectContaining({ activo: true, canales: ["SUCURSAL", "WEB"] }), "Editar la línea de crédito Personal Publicado (CP-2)"));
  });

  it("la documentación y los datos se cargan aunque la línea esté publicada", async () => {
    // Regresión: con la línea publicada el componente quedaba en sólo lectura y no se podía agregar.
    creditos.editarRequisitos.mockResolvedValue(PUBLICADO);
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u, "Personal Publicado");

    await u.click(await screen.findByText("Documentación y datos"));
    await u.click(screen.getByRole("button", { name: /Agregar “Documentación y datos”/ }));
    await u.click(screen.getByRole("button", { name: "＋ Otro documento" }));
    await u.type(screen.getByLabelText("Documento 1"), "Orden médica");
    await u.click(screen.getByRole("button", { name: "Guardar documentación y datos" }));

    await waitFor(() => expect(creditos.editarRequisitos).toHaveBeenCalledWith("p2", expect.objectContaining({
      activo: true, documentos: [expect.objectContaining({ codigo: "ORDEN_MEDICA", titulo: "Orden médica" })] }), "Editar la línea de crédito Personal Publicado (CP-2)"));
  });

  it("el tope del crédito (% del sueldo) se configura por línea y se guarda", async () => {
    creditos.editarDisponibilidad.mockResolvedValue(PUBLICADO);
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u, "Personal Publicado");

    await u.click(await screen.findByText("Disponibilidad"));
    const tope = screen.getByLabelText("Tope del crédito (% del sueldo)");
    await u.clear(tope);
    await u.type(tope, "25");
    await u.click(screen.getByRole("button", { name: "Guardar disponibilidad" }));

    await waitFor(() => expect(creditos.editarDisponibilidad).toHaveBeenCalledWith("p2",
      expect.objectContaining({ afectacionMaxPct: 25 }), "Editar la línea de crédito Personal Publicado (CP-2)"));
  });

  it("la antigüedad mínima se declara en años y viaja en meses", async () => {
    creditos.editarDisponibilidad.mockResolvedValue(PUBLICADO);
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u, "Personal Publicado");

    await u.click(await screen.findByText("Disponibilidad"));
    await u.type(screen.getByLabelText("Antigüedad mín. (años)"), "2");
    await u.click(screen.getByRole("button", { name: "Guardar disponibilidad" }));

    await waitFor(() => expect(creditos.editarDisponibilidad).toHaveBeenCalledWith("p2",
      expect.objectContaining({ antiguedadMinMeses: 24 }), "Editar la línea de crédito Personal Publicado (CP-2)"));
  });

  it("la línea decide si las cuotas pueden vencer después de la edad máxima", async () => {
    creditos.editarDisponibilidad.mockResolvedValue(PUBLICADO);
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u, "Personal Publicado");

    await u.click(await screen.findByText("Disponibilidad"));
    const campo = screen.getByLabelText("Cuotas después de la edad máxima");
    expect(campo).toHaveValue("true");                         // por defecto se permite, como hasta ahora
    await u.selectOptions(campo, "false");
    await u.click(screen.getByRole("button", { name: "Guardar disponibilidad" }));

    await waitFor(() => expect(creditos.editarDisponibilidad).toHaveBeenCalledWith("p2",
      expect.objectContaining({ permiteCuotasMasAllaEdadMax: false }), "Editar la línea de crédito Personal Publicado (CP-2)"));
  });

  it("la prueba en vivo muestra validaciones y cronograma", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    await u.click(await screen.findByRole("button", { name: /Probar en vivo/ }));
    expect(await screen.findByText("Prueba en vivo")).toBeInTheDocument();
    expect(screen.getByText(/Cronograma proyectado/)).toBeInTheDocument();
    expect(screen.getByText("Σ capital = monto")).toBeInTheDocument();
  });

  it("comparar versiones muestra las diferencias", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    await u.click(await screen.findByRole("button", { name: /Comparar/ }));
    const modal = await screen.findByRole("dialog", { name: "Comparar versiones" });
    expect(within(modal).getByText("TNA %")).toBeInTheDocument();
    expect(within(modal).getByText("60")).toBeInTheDocument();
  });

  it("el inspector muestra el JSON de la línea", async () => {
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    await u.click(await screen.findByRole("button", { name: "Datos" }));
    await waitFor(() => expect(creditos.ppRaw).toHaveBeenCalledWith("p1"));
    expect(await screen.findByRole("dialog", { name: /inspector/ })).toBeInTheDocument();
  });

  it("en sólo lectura el builder no deja editar ni publicar", async () => {
    sesion(["creditos:read"]);
    const u = userEvent.setup();
    render(<ConfigurarCreditosPage />);
    await abrirLinea(u);

    expect(await screen.findByLabelText("Monto mínimo")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Publicar" })).toBeDisabled();
  });
});
