import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../api/tesoreria", async (orig) => ({
  ...(await orig()),
  verLote: vi.fn(), aprobarLote: vi.fn(), rechazarLote: vi.fn(), excluirPago: vi.fn(), incluirPago: vi.fn(),
  cuentasOrigen: vi.fn(),
  enviarLote: vi.fn(), actualizarLote: vi.fn(), reintentarPago: vi.fn(), resolverPago: vi.fn(),
  reintentarFallidos: vi.fn(), archivoAltaCuentas: vi.fn(),
}));

import * as api from "../../../api/tesoreria";
import LotePage from "./LotePage";

const P1 = { id: 11, beneficiario: "PEREZ JUAN", documento: "20301234569", cbu: "2850590940090418135201", monto: 500000,
             concepto: "Desembolso", estado: "PENDIENTE", motivo: "", id_operacion_ib: "" };
const P2 = { ...P1, id: 12, beneficiario: "GOMEZ ANA", monto: 300000 };
const BASE = {
  id: 3, codigo: "LOT-2026-00003", origen: "CREDITOS", descripcion: "Desembolsos", referencia_origen: "r",
  estado: "PENDIENTE_APROBACION", simulado: false, cantidad: 2, total: 800000, por_estado: { PENDIENTE: 2 },
  creado_en: "2026-09-22T10:00:00", creado_por: "ana", pagos: [P1, P2], aprobaciones: [], niveles: 1, nivel_actual: 1,
  puede_aprobar: true, motivo_no_aprueba: "", puede_enviar: true, puede_editar: true, envio_simulado: true,
  eventos: [{ fecha: "2026-09-22T10:00:00", usuario: "ana", accion: "ALTA", detalle: "2 pago(s)" }],
};

const CUENTAS = {
  items: [
    { account_number: "99900011122", account_type: "CC", bank_number: "011", nombre: "Cuenta de pagos", predeterminada: true },
    { account_number: "46600513539", account_type: "CA", bank_number: "017", nombre: "Recaudación", predeterminada: false },
  ],
  error: "",
};

function montar(lote, cuentas = CUENTAS) {
  api.verLote.mockResolvedValue(lote);
  api.cuentasOrigen.mockResolvedValue(cuentas);
  render(
    <MemoryRouter initialEntries={["/lotes/3"]}>
      <Routes><Route path="/lotes/:id" element={<LotePage />} /></Routes>
    </MemoryRouter>,
  );
}

describe("LotePage", () => {
  beforeEach(() => vi.clearAllMocks());

  it("muestra pagos, historial y aviso de simulación", async () => {
    montar(BASE);
    expect(await screen.findByText("Lote LOT-2026-00003")).toBeInTheDocument();
    expect(screen.getByText("PEREZ JUAN")).toBeInTheDocument();
    expect(screen.getByText(/Modo simulación activo/)).toBeInTheDocument();
    expect(screen.getByText("alta")).toBeInTheDocument();
  });

  it("el lote de una orden de pago la muestra y no deja excluir pagos", async () => {
    montar({ ...BASE, orden_pago: { id: 4, codigo: "OP-2026-00004", estado: "CONFECCIONADA" } });
    expect(await screen.findByRole("link", { name: "OP-2026-00004" })).toBeInTheDocument();
    expect(screen.getByText(/sus pagos no se excluyen/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Excluir" })).toBeNull();
    expect(screen.getByRole("button", { name: /Aprobar/ })).toBeInTheDocument();
  });

  it("excluir pide motivo", async () => {
    api.excluirPago.mockResolvedValue({ ...BASE, pagos: [{ ...P1, estado: "EXCLUIDO", motivo: "CBU dudoso" }, P2] });
    montar(BASE);
    const fila = (await screen.findByText("PEREZ JUAN")).closest("tr");
    await userEvent.click(within(fila).getByRole("button", { name: "Excluir" }));
    const dialogo = screen.getByRole("dialog", { name: /Excluir el pago/ });
    const boton = within(dialogo).getByRole("button", { name: "Excluir" });
    expect(boton).toBeDisabled();
    await userEvent.type(within(dialogo).getByRole("textbox"), "CBU dudoso");
    await userEvent.click(boton);
    expect(api.excluirPago).toHaveBeenCalledWith(3, 11, "CBU dudoso");
    expect(await screen.findByText("Pago excluido.")).toBeInTheDocument();
  });

  it("aprobar con confirmación", async () => {
    api.aprobarLote.mockResolvedValue({ ...BASE, estado: "APROBADO" });
    montar(BASE);
    await userEvent.click(await screen.findByRole("button", { name: /Aprobar/ }));
    await userEvent.click(within(screen.getByRole("dialog", { name: /Aprobar el lote/ })).getByRole("button", { name: "Aprobar" }));
    expect(api.aprobarLote).toHaveBeenCalledWith(3);
    expect(await screen.findByText("Lote aprobado: listo para enviar.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Enviar por Interbanking/ })).toBeInTheDocument();
  });

  it("quien no puede aprobar ve el motivo", async () => {
    montar({ ...BASE, puede_aprobar: false, motivo_no_aprueba: "Cuatro ojos: no podés aprobar un lote que cargaste vos." });
    expect(await screen.findByText(/Cuatro ojos/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Aprobar/ })).not.toBeInTheDocument();
  });

  it("enviar un lote aprobado desde la cuenta predeterminada", async () => {
    api.enviarLote.mockResolvedValue({ ...BASE, estado: "CONFIRMADO", simulado: true, por_estado: { CONFIRMADO: 2 },
                                       pagos: [{ ...P1, estado: "CONFIRMADO" }, { ...P2, estado: "CONFIRMADO" }] });
    montar({ ...BASE, estado: "APROBADO" });
    const select = await screen.findByLabelText("Cuenta desde la que se paga");
    await waitFor(() => expect(select).toHaveValue("99900011122"));
    await userEvent.click(screen.getByRole("button", { name: /Enviar por Interbanking/ }));
    const conf = screen.getByRole("dialog", { name: "Enviar por Interbanking" });
    expect(conf).toHaveTextContent("011/99900011122/CC · Cuenta de pagos");
    expect(conf).toHaveTextContent("no se mueve dinero");
    await userEvent.click(within(conf).getByRole("button", { name: "Enviar" }));
    expect(api.enviarLote).toHaveBeenCalledWith(3, "99900011122", "Enviar el lote LOT-2026-00003 a Interbanking");
    expect(await screen.findByText(/se envió en modo simulación/)).toBeInTheDocument();
  });

  it("se puede elegir otra cuenta de origen", async () => {
    api.enviarLote.mockResolvedValue({ ...BASE, estado: "ENVIADO" });
    montar({ ...BASE, estado: "APROBADO" });
    const select = await screen.findByLabelText("Cuenta desde la que se paga");
    await waitFor(() => expect(select).toHaveValue("99900011122"));
    await userEvent.selectOptions(select, "46600513539");
    await userEvent.click(screen.getByRole("button", { name: /Enviar por Interbanking/ }));
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Enviar" }));
    expect(api.enviarLote).toHaveBeenCalledWith(3, "46600513539", "Enviar el lote LOT-2026-00003 a Interbanking");
  });

  it("sin cuentas no deja enviar y dice qué configurar", async () => {
    montar({ ...BASE, estado: "APROBADO" }, { items: [], error: "No se pudieron listar las cuentas del banco" });
    expect(await screen.findByText(/cargá la cuenta de pagos en Interbanking/)).toBeInTheDocument();
    expect(screen.getByText("No se pudieron listar las cuentas del banco")).toBeInTheDocument();
    expect(screen.getByLabelText("Cuenta desde la que se paga")).toHaveTextContent("Sin cuentas disponibles");
    expect(screen.getByRole("button", { name: /Enviar por Interbanking/ })).toBeDisabled();
  });

  it("un lote en curso muestra desde qué cuenta se pagó", async () => {
    montar({ ...BASE, estado: "ENVIADO", enviado_por: "teso", enviado_en: "2026-09-22T11:00:00",
             cuenta_origen: { account_number: "46600513539", account_type: "CA", bank_number: "017", nombre: "Recaudación" } });
    expect(await screen.findByText(/desde 017\/46600513539\/CA · Recaudación/)).toBeInTheDocument();
    expect(api.cuentasOrigen).not.toHaveBeenCalled();     // sólo se consultan si hay que enviar
  });

  it("un pago incierto se resuelve indicando qué se verificó", async () => {
    const lote = { ...BASE, estado: "CON_ERRORES", por_estado: { INCIERTO: 1, CONFIRMADO: 1 },
                   pagos: [{ ...P1, estado: "INCIERTO", motivo: "Sin respuesta" }, { ...P2, estado: "CONFIRMADO" }] };
    api.resolverPago.mockResolvedValue({ ...lote, pagos: [{ ...P1, estado: "FALLIDO" }, lote.pagos[1]] });
    montar(lote);
    await userEvent.click(await screen.findByRole("button", { name: "Resolver" }));
    const d = screen.getByRole("dialog", { name: /Resolver el pago/ });
    await userEvent.click(within(d).getByLabelText("No salió"));
    await userEvent.type(within(d).getByRole("textbox"), "No figura en el extracto");
    await userEvent.click(within(d).getByRole("button", { name: "Registrar" }));
    expect(api.resolverPago).toHaveBeenCalledWith(3, 11, "FALLIDO", "No figura en el extracto");
  });

  it("el reporte de envío lista las cuentas a habilitar y reintenta los fallidos", async () => {
    const NO_HAB = "Interbanking rechazó la transferencia: 1078 - El operador no tiene acceso o no existe la cuenta crédito";
    const lote = { ...BASE, estado: "CON_ERRORES", por_estado: { FALLIDO: 1, ENVIADO: 1 },
                   pagos: [{ ...P1, estado: "FALLIDO", motivo: NO_HAB, cuenta_sin_habilitar: "DESTINO", enviado_por: "teso" },
                           { ...P2, cbu: "0070023830004026519507", estado: "ENVIADO", id_operacion_ib: "OP-9", enviado_por: "teso" }] };
    api.reintentarFallidos.mockResolvedValue({ ...lote, estado: "ENVIADO", reenviados: 1, salteados: 0,
                                               pagos: [{ ...lote.pagos[0], estado: "ENVIADO" }, lote.pagos[1]] });
    montar(lote, { ...CUENTAS, operador: "portezuelo" });

    expect(await screen.findByText("Reporte de envío")).toBeInTheDocument();
    expect(screen.getByText(/1 realizada\(s\) por/)).toBeInTheDocument();
    expect(screen.getByText(/1 no realizada\(s\) por/)).toBeInTheDocument();
    expect(await screen.findByText("portezuelo")).toBeInTheDocument();          // a quién habilitarle la cuenta
    expect(screen.getByText(/una cuenta destino que no está habilitada/)).toBeInTheDocument();
    expect(screen.getByText(/28505909 40090418135201 · PEREZ JUAN \(20301234569\)/)).toBeInTheDocument();
    expect(screen.getAllByText("Enviado por teso")).toHaveLength(2);

    await userEvent.click(screen.getByRole("button", { name: /Reintentar fallidos \(1\)/ }));
    await userEvent.click(within(screen.getByRole("dialog", { name: /Reintentar los pagos fallidos/ }))
      .getByRole("button", { name: "Reintentar" }));
    expect(api.reintentarFallidos).toHaveBeenCalledWith(3);
    expect(await screen.findByText("1 pago(s) reenviado(s).")).toBeInTheDocument();
  });

  it("sin cuentas por habilitar no consulta el operador ni ofrece reintentar", async () => {
    montar({ ...BASE, estado: "CONFIRMADO", por_estado: { CONFIRMADO: 2 },
             pagos: [{ ...P1, estado: "CONFIRMADO" }, { ...P2, estado: "CONFIRMADO" }] });
    expect(await screen.findByText(/2 realizada\(s\) por/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Descargar reporte/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Reintentar fallidos/ })).toBeNull();
    expect(api.cuentasOrigen).not.toHaveBeenCalled();
  });

  it("muestra el error del servidor", async () => {
    api.aprobarLote.mockRejectedValue({ response: { data: { detail: "El lote cambió." } } });
    montar(BASE);
    await userEvent.click(await screen.findByRole("button", { name: /Aprobar/ }));
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Aprobar" }));
    expect(await screen.findByText("El lote cambió.")).toBeInTheDocument();
  });
  describe("archivo de alta de cuentas para Interbanking", () => {
    const ARCHIVO = { nombre: "ALTA_CUENTAS_LOT-2026-00003_20261027.txt", contenido: "1X79555A...\r\n", cuentas: 2, omitidas: [] };
    beforeEach(() => {
      URL.createObjectURL = vi.fn(() => "blob:x");
      URL.revokeObjectURL = vi.fn();
      vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});   // jsdom no navega
    });

    it("desde el lote aprobado baja el archivo con todas las cuentas y dice dónde subirlo", async () => {
      api.archivoAltaCuentas.mockResolvedValue(ARCHIVO);
      montar({ ...BASE, estado: "APROBADO" });
      await userEvent.click(await screen.findByRole("button", { name: /Archivo de alta de cuentas/ }));
      expect(api.archivoAltaCuentas).toHaveBeenCalledWith(3, false);
      expect(URL.createObjectURL).toHaveBeenCalled();
      expect(await screen.findByText(/Se descargó ALTA_CUENTAS_LOT-2026-00003_20261027.txt con 2 cuenta\(s\)/)).toBeInTheDocument();
      expect(screen.getByText(/Alta y Modificación desde Archivo/)).toBeInTheDocument();
    });

    it("avisa qué cuentas quedaron afuera por no tener CUIT válido", async () => {
      api.archivoAltaCuentas.mockResolvedValue({ ...ARCHIVO, cuentas: 1, omitidas: [
        { beneficiario: "GOMEZ ANA", cbu: "2850590940090418135201", documento: "123", motivo: "Sin CUIT/CUIL válido" }] });
      montar({ ...BASE, estado: "APROBADO" });
      await userEvent.click(await screen.findByRole("button", { name: /Archivo de alta de cuentas/ }));
      expect(await screen.findByText(/Quedaron fuera del archivo 1 cuenta/)).toBeInTheDocument();
      expect(screen.getByText(/GOMEZ ANA \(123\)/)).toBeInTheDocument();
    });

    it("después del envío ofrece el archivo sólo con las cuentas de los fallidos", async () => {
      api.archivoAltaCuentas.mockResolvedValue({ ...ARCHIVO, cuentas: 1 });
      montar({ ...BASE, estado: "CON_ERRORES", por_estado: { FALLIDO: 1, CONFIRMADO: 1 },
               pagos: [{ ...P1, estado: "FALLIDO", motivo: "1078" }, { ...P2, estado: "CONFIRMADO" }] });
      await userEvent.click(await screen.findByRole("button", { name: /Alta de cuentas de los fallidos/ }));
      expect(api.archivoAltaCuentas).toHaveBeenCalledWith(3, true);
    });

    it("muestra el error si no hay cuentas para dar de alta", async () => {
      api.archivoAltaCuentas.mockRejectedValue({ response: { data: { detail: "Ninguna cuenta tiene CUIT/CUIL válido" } } });
      montar({ ...BASE, estado: "APROBADO" });
      await userEvent.click(await screen.findByRole("button", { name: /Archivo de alta de cuentas/ }));
      expect(await screen.findByText(/Ninguna cuenta tiene CUIT\/CUIL válido/)).toBeInTheDocument();
    });
  });
});
