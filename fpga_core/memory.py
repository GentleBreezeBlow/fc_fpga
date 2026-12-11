"""Memory-port extraction and FPGA SP-RAM instantiation generation.

Fixes the broken ``gen_mbist_fpgafiles()`` from the original script by:
1. Separating port extraction (pure computation) from code generation.
2. Returning structured data instead of printing + immediately deleting.
3. Producing FPGA single-port RAM instantiations for each memory port found.

Also generates complete FPGA wrapper files (mbist_wrap/fpga_v from rtl_v)
with ``fpga_spram`` instances replacing vendor memory primitives.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .config import MEM_PORT_PATTERNS, RE_MODULE, RE_PORT

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class MemoryPort:
    """A single memory interface extracted from a Verilog wrapper."""

    index: int
    clk: str = ""
    addr: str = ""
    addr_width: int = 1
    me: str = ""
    ram_we: str = ""
    wdata: str = ""
    wdata_width: int = 1
    rdata: str = ""
    rdata_width: int = 1
    mem_depth: int = 2

    @property
    def mem_width(self) -> int:
        """Memory data width rounded up to the nearest multiple of 8.

        For non-power-of-2 or non-byte-multiple bus widths (e.g. 39 bits),
        pads to the next 8-bit boundary (→ 40 bits for 39).
        """
        w = max(self.rdata_width, self.wdata_width)
        return ((w + 7) // 8) * 8

    @property
    def byte_width(self) -> int:
        """Number of byte-lane write-enable bits = MEMWIDTH / BYTEWIDTH."""
        return max(self.mem_width // 8, 1)

    def to_spram_instantiation(self) -> str:
        """Generate a Verilog ``fpga_spram`` instantiation for this port.

        Signal widths that are not multiples of 8 are padded with leading
        zeros to the next byte boundary.
        """
        # Pad wdata / rdata to mem_width if needed
        wdata_pad = self.mem_width - self.wdata_width
        wdata_expr = self.wdata
        if wdata_pad > 0:
            wdata_expr = f"{{{{{wdata_pad}{{1'b0}}}}, {self.wdata}}}"

        rdata_pad = self.mem_width - self.rdata_width
        rdata_expr = self.rdata
        if rdata_pad > 0:
            rdata_expr = f"{{{{{rdata_pad}{{1'b0}}}}, {self.rdata}}}"

        return (
            f"fpga_spram #(\n"
            f"    .MEMDEPTH ({self.mem_depth}),\n"
            f"    .MEMWIDTH ({self.mem_width}),\n"
            f"    .BYTEWIDTH(8),\n"
            f"    .ADDRWIDTH({self.addr_width}),\n"
            f"    .MEMTYPE (\"block\" )\n"
            f")\n"
            f"mem_{self.index}(\n"
            f"    .ram_clk  ({self.clk}),\n"
            f"    .ram_addr ({self.addr}),\n"
            f"    .ram_me   ({self.me}),\n"
            f"    .ram_we   ({self.ram_we}),\n"
            f"    .ram_wdata({wdata_expr}),\n"
            f"    .ram_rdata({rdata_expr})\n"
            f");"
        )

    def to_spram_block(self) -> list[str]:
        """Generate Verilog lines for this port with safe output connections.

        When the fpga_spram MEMWIDTH exceeds the module output port width
        (non-byte-multiple rdata), declares an intermediate wire so that
        ram_rdata drives a net instead of a concatenation expression.
        """
        lines: list[str] = []
        rdata_pad = self.mem_width - self.rdata_width
        wdata_pad = self.mem_width - self.wdata_width

        # rdata: output from fpga_spram -- must connect to a wire, not an expression
        if rdata_pad > 0:
            rdata_wire = f"mem_rdata_{self.index}"
            lines.append(f"wire [{self.mem_width - 1}:0] {rdata_wire};")
            rdata_conn = rdata_wire
        else:
            rdata_conn = self.rdata

        # wdata: input to fpga_spram -- concatenation expression is fine
        if wdata_pad > 0:
            wdata_conn = f"{{{{{wdata_pad}{{1'b0}}}}, {self.wdata}}}"
        else:
            wdata_conn = self.wdata

        lines.append(f"fpga_spram #(")
        lines.append(f"    .MEMDEPTH ({self.mem_depth}),")
        lines.append(f"    .MEMWIDTH ({self.mem_width}),")
        lines.append(f"    .BYTEWIDTH(8),")
        lines.append(f"    .ADDRWIDTH({self.addr_width}),")
        lines.append(f"    .MEMTYPE (\"block\" )")
        lines.append(f")")
        lines.append(f"mem_{self.index}(")
        lines.append(f"    .ram_clk  ({self.clk}),")
        lines.append(f"    .ram_addr ({self.addr}),")
        lines.append(f"    .ram_me   ({self.me}),")
        lines.append(f"    .ram_we   ({self.ram_we}),")
        lines.append(f"    .ram_wdata({wdata_conn}),")
        lines.append(f"    .ram_rdata({rdata_conn})")
        lines.append(f");")

        if rdata_pad > 0:
            if self.rdata_width == 1:
                lines.append(f"assign {self.rdata} = {rdata_wire}[0];")
            else:
                lines.append(f"assign {self.rdata} = {rdata_wire}[{self.rdata_width - 1}:0];")

        return lines


@dataclass
class MemoryWrapperResult:
    """Complete parse result for one memory wrapper file."""

    file_path: Path
    module_name: str = ""
    ports: list[MemoryPort] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def extract_memory_ports(file_path: Path) -> MemoryWrapperResult:
    """Parse a memory-wrapper Verilog file and extract memory ports.

    This function returns structured data -- unlike the original script it
    does NOT delete the results after computing them.

    Returns:
        :class:`MemoryWrapperResult` with the module name and discovered ports.
    """
    result = MemoryWrapperResult(file_path=file_path)

    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.error("Cannot read %s: %s", file_path, exc)
        return result

    # Extract module name
    mod_match = RE_MODULE.search(content)
    if not mod_match:
        logger.warning("No module declaration found in %s", file_path)
        return result

    result.module_name = mod_match.group(1)
    ports_text = mod_match.group(2)

    # Parse ports
    ports_raw = _parse_port_list(ports_text)
    mem_groups = _classify_memory_ports(ports_raw)

    if not mem_groups:
        logger.warning("No memory ports found in %s", file_path)
        return result

    logger.info("%s: found %d memory port(s)", file_path.name, len(mem_groups))

    is_rom = "rom" in file_path.stem.lower()

    for idx, signals in mem_groups.items():
        port = _build_memory_port(idx, signals, is_rom, file_path)
        if port:
            result.ports.append(port)

    return result


def generate_fpga_memory_file(
    wrapper_path: Path,
    output_dir: Path,
) -> Optional[Path]:
    """Full pipeline: parse wrapper -> generate SP-RAM -> write output file.

    Returns the path to the generated file, or ``None`` if no ports found.
    """
    result = extract_memory_ports(wrapper_path)
    if not result.ports:
        return None

    output_path = output_dir / f"{result.module_name}_fpga_mem.v"
    lines: list[str] = [
        "// Auto-generated FPGA memory instantiations\n",
        f"// Source: {wrapper_path}\n",
        "// Generator: fpga_core.memory\n",
        "\n",
    ]

    for port in result.ports:
        lines.append(port.to_spram_instantiation())
        lines.append("\n")

    output_path.write_text("".join(lines), encoding="utf-8")
    logger.info("Wrote FPGA memory file: %s", output_path)
    return output_path


# ---------------------------------------------------------------------------
# ECC-split memory generation (DMA 110-bit / CAN 104-bit)
# ---------------------------------------------------------------------------

def _is_ecc_split(module_name: str, data_width: int) -> tuple[int, int, int, str] | None:
    """Return ``(data_bits, ecc_count, ecc_width, style)`` if this block needs
    ECC-split memory, otherwise ``None``.

    * DMA  -- data_width=110, ``"dma"`` in module name -> 64-bit data + 9x5-bit ECC
    * CAN  -- data_width=104, ``"can"`` or ``"flexcan"`` in module name
            -> 64-bit data + 8x5-bit ECC
    * CPPE_CACHE -- data_width=36, ``"cppe_cache"`` in module name
            -> 32-bit data + 1x4-bit ECC via fpga_mem
    """
    name = module_name.lower()
    if data_width == 110 and "dma" in name:
        return (64, 9, 5, "default")
    if data_width == 104 and ("can" in name or "flexcan" in name):
        return (64, 8, 5, "default")
    if data_width == 39 and "rom" in name:
        return (32, 1, 7, "default")
    if data_width == 72 and "rom" in name:
        return (64, 1, 8, "default")
    if data_width == 36 and "cppe_cache" in name:
        return (32, 1, 4, "cache")
    return None


def _ecc_wem_chunks(
    data_bits: int, ecc_count: int, ecc_width: int, wem_width: int,
) -> list[tuple[int, int]]:
    """Return ``(msb, lsb)`` for each WEM-chunk of the *ram_we* reduction.

    Chunks are ordered matching the template: overflow-ECC chunks first (highest
    bits), then data-byte chunks (MSB->LSB).  Each chunk maps to one bit of the
    generated ``ram_we`` wire -- ``ram_we[0]`` corresponds to the last chunk.
    """
    data_bytes = data_bits // 8
    ecc_start = data_bits
    chunks: list[tuple[int, int]] = []

    # 1. Overflow ECC chunks (top of WEM range, highest bits first)
    overflow = ecc_count - data_bytes
    for j in range(overflow - 1, -1, -1):
        idx = data_bytes + j
        msb = ecc_start + (idx + 1) * ecc_width - 1
        lsb = ecc_start + idx * ecc_width
        msb = min(msb, wem_width - 1)
        chunks.append((msb, lsb))

    # 2. Data-byte chunks (MSB -> LSB)
    for i in range(data_bytes - 1, -1, -1):
        chunks.append((i * 8 + 7, i * 8))

    return chunks


def _gen_ecc_ram_we_wire(
    block_idx: int,
    we_expr: str,
    wem_name: str,
    chunks: list[tuple[int, int]],
) -> str:
    """Generate the ``ram_we`` wire declaration for one ECC-split memory block.

    Returns a single-line Verilog ``wire [N-1:0] ram_we_<idx> = ...;``
    declaration.
    """
    nbits = len(chunks)
    reductions = []
    for msb, lsb in chunks:
        if msb == lsb:
            reductions.append(f"&{wem_name}[{msb}]")
        else:
            reductions.append(f"&{wem_name}[{msb}:{lsb}]")
    # WEN is active-low (0 = write-enabled), ram_we is active-high (1 = enabled),
    # so invert the whole byte-lane reduction with ~{...}.
    inner = "~{" + ", ".join(reductions) + "}"
    return (
        f"wire [{nbits - 1}:0] ram_we_{block_idx} = {{{nbits}{{{we_expr}}}}} & {inner};"
    )


def _gen_ecc_split_body(
    block_idx: int,
    clk_name: str,
    addr_full: str,
    me_expr: str,
    ram_we_sig: str,
    wdata_name: str,
    rdata_name: str,
    addr_width: int,
    mem_depth: int,
    data_bits: int,
    ecc_count: int,
    ecc_width: int,
    ecc_we_expr: str | None = None,
) -> list[str]:
    """Generate Verilog lines for the data+ECC fpga_spram instances of one
    ECC-split memory block (DMA/CAN style).

    Returns a list of lines (already indented with ``  ``).

    * ``ram_we_sig`` -- name of the local ram_we wire (e.g. ``ram_we_0``).
    * ``ecc_we_expr`` -- if given, used directly as ECC ram_we instead of
      ``ram_we_sig[i]`` (e.g. for ROM where ECC is gated by GWEN alone).
    """
    lines: list[str] = []
    data_bytes = data_bits // 8

    # ---- data fpga_spram -----------------------------------------------------
    lines.append("")
    lines.append("  fpga_spram #(")
    lines.append(f"      .MEMDEPTH ({mem_depth}),")
    lines.append(f"      .MEMWIDTH ({data_bits}),")
    lines.append(f"      .BYTEWIDTH(8),")
    lines.append(f"      .ADDRWIDTH({addr_width}),")
    lines.append(f"      .MEMTYPE  (\"block\")")
    lines.append(f"  )")
    lines.append(f"  mem_{data_bits}_{block_idx}(")
    lines.append(f"      .ram_clk  ({clk_name}),")
    lines.append(f"      .ram_addr ({addr_full}),")
    lines.append(f"      .ram_me   ({me_expr}),")
    lines.append(f"      .ram_we   ({ram_we_sig}[{data_bytes - 1}:0]),")
    lines.append(f"      .ram_wdata({wdata_name}[{data_bits - 1}:0]),")
    lines.append(f"      .ram_rdata({rdata_name}[{data_bits - 1}:0])")
    lines.append(f"  );")

    # ---- ECC fpga_spram (ecc_width-bit each) in a generate loop ---------------
    ecc_ram_we = (
        ecc_we_expr
        if ecc_we_expr is not None
        else f"{ram_we_sig}[i_{block_idx}]"
    )
    lines.append("")
    lines.append(f"  genvar i_{block_idx};")
    lines.append(f"  generate")
    lines.append(f"  for(i_{block_idx}=0;i_{block_idx}<{ecc_count};i_{block_idx}=i_{block_idx}+1)")
    lines.append(f"  begin:gen_upecc_{block_idx}")
    lines.append(f"  fpga_spram #(")
    lines.append(f"      .MEMDEPTH ({mem_depth}),")
    lines.append(f"      .MEMWIDTH ({ecc_width}),")
    lines.append(f"      .BYTEWIDTH({ecc_width}),")
    lines.append(f"      .ADDRWIDTH({addr_width}),")
    lines.append(f"      .MEMTYPE  (\"block\")")
    lines.append(f"  )")
    lines.append(f"  ecc(")
    lines.append(f"      .ram_clk  ({clk_name}),")
    lines.append(f"      .ram_addr ({addr_full}),")
    lines.append(f"      .ram_me   ({me_expr}),")
    lines.append(f"      .ram_we   ({ecc_ram_we}),")
    lines.append(f"      .ram_wdata({wdata_name}[{data_bits}+{ecc_width}*i_{block_idx}+:{ecc_width}]),")
    lines.append(f"      .ram_rdata({rdata_name}[{data_bits}+{ecc_width}*i_{block_idx}+:{ecc_width}])")
    lines.append(f"  );")
    lines.append(f"  end")
    lines.append(f"  endgenerate")

    return lines


def _gen_cache_ecc_body(
    block_idx: int,
    clk_name: str,
    addr_full: str,
    me_expr: str,
    we_expr: str,
    wem_name: str,
    wdata_name: str,
    rdata_name: str,
    addr_width: int,
    mem_depth: int,
    data_bits: int,
    ecc_width: int,
) -> list[str]:
    """Generate Verilog lines for a cache-style ECC-split memory block.

    Uses ``fpga_spram`` for the data portion and ``fpga_mem`` for the ECC
    portion (raw WEM passthrough, no generate loop).

    Example for 36-bit (32 data + 4 ECC)::

        wire [3:0] ram_we_0 = {4{WE}} & ~{&WEM[31:24], ..., &WEM[7:0]};
        fpga_spram #(.MEMWIDTH(32)) mem_32_0(...);
        fpga_mem   #(.MEMWIDTH(4), .NO_WEM(0)) ecc(.WEM(WEM[35:32]), ...);
    """
    data_bytes = data_bits // 8

    # RAM_WE wire — data byte-lane reduction
    reductions = []
    for i in range(data_bytes - 1, -1, -1):
        msb = (i + 1) * 8 - 1
        lsb = i * 8
        reductions.append(f"&{wem_name}[{msb}:{lsb}]")
    # WEN is active-low (0 = write-enabled), ram_we is active-high (1 = enabled),
    # so invert the whole byte-lane reduction with ~{...}.
    inner = "~{" + ", ".join(reductions) + "}"
    ram_we_wire = (
        f"wire [{data_bytes - 1}:0] ram_we_{block_idx}"
        f" = {{{data_bytes}{{{we_expr}}}}} & {inner};"
    )

    ecc_start = data_bits

    lines: list[str] = []
    lines.append("")
    lines.append(f"  {ram_we_wire}")

    # ---- Data fpga_spram -----------------------------------------------------
    lines.append("")
    lines.append("  fpga_spram #(")
    lines.append(f"      .MEMDEPTH ({mem_depth}),")
    lines.append(f"      .MEMWIDTH ({data_bits}),")
    lines.append(f"      .BYTEWIDTH(8),")
    lines.append(f"      .ADDRWIDTH({addr_width}),")
    lines.append(f"      .MEMTYPE  (\"block\")")
    lines.append(f"  )")
    lines.append(f"  mem_{data_bits}_{block_idx}(")
    lines.append(f"      .ram_clk  ({clk_name}),")
    lines.append(f"      .ram_addr ({addr_full}),")
    lines.append(f"      .ram_me   ({me_expr}),")
    lines.append(f"      .ram_we   (ram_we_{block_idx}[{data_bytes - 1}:0]),")
    lines.append(f"      .ram_wdata({wdata_name}[{data_bits - 1}:0]),")
    lines.append(f"      .ram_rdata({rdata_name}[{data_bits - 1}:0])")
    lines.append(f"  );")

    # ---- ECC fpga_mem ---------------------------------------------------------
    lines.append("")
    lines.append(f"  fpga_mem #(")
    lines.append(f"      .MEMDEPTH ({mem_depth}),")
    lines.append(f"      .MEMWIDTH ({ecc_width}),")
    lines.append(f"      .NO_WEM   (0)")
    lines.append(f"  )")
    lines.append(f"  ecc_{block_idx}(")
    lines.append(f"      .CLK      ({clk_name}),")
    lines.append(f"      .ADR      ({addr_full}),")
    lines.append(f"      .WEM      ({wem_name}[{ecc_start + ecc_width - 1}:{ecc_start}]),")
    lines.append(f"      .WE       ({we_expr}),")
    lines.append(f"      .ME       ({me_expr}),")
    lines.append(f"      .D        ({wdata_name}[{ecc_start + ecc_width - 1}:{ecc_start}]),")
    lines.append(f"      .Q        ({rdata_name}[{ecc_start + ecc_width - 1}:{ecc_start}])")
    lines.append(f"  );")

    return lines


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _is_dual_port(signals: dict) -> bool:
    """Return ``True`` if the signal group represents a dual-port memory
    (u65-style: separate read/write clocks, addresses, and data ports).

    Dual-port groups have ``clka`` + ``clkb`` (read + write clocks) instead
    of the single ``clk`` signal.
    """
    return "clka" in signals and "clkb" in signals


def _gen_sdpram_block(
    idx: int,
    signals: dict,
) -> list[str]:
    """Generate Verilog lines for an ``fpga_sdpram`` instantiation.

    Maps u65-style dual-port signals to the XPM simple-dual-port RAM:

    * Port A (read):  CLKA → rd_clk,  CENA → rd_en,  AA → rd_addr,  QA ← rd_data
    * Port B (write): CLKB → wr_clk,  CENB → wr_en,  AB → wr_addr,  DB → wr_data

    Returns a list of Verilog lines (already indented with ``  ``).
    """
    # -- Read port (A) --------------------------------------------------------
    clka_name = signals["clka"][0]
    cena_name = signals["cena"][0]
    aa_name, aa_width, aa_range = signals["aa"]
    qa_name, qa_width, qa_range = signals["qa"]

    # -- Write port (B) -------------------------------------------------------
    clkb_name = signals["clkb"][0]
    cenb_name = signals["cenb"][0]
    ab_name, ab_width, ab_range = signals["ab"]
    db_name, db_width, db_range = signals["db"]

    # -- Memory dimensions ----------------------------------------------------
    # Use max of both addr widths (should match in practice)
    addr_width = max(aa_width, ab_width)
    mem_depth = 1 << addr_width
    data_width = max(qa_width, db_width)
    # Pad to byte boundary for XPM compatibility
    mem_width = ((data_width + 7) // 8) * 8
    byte_width = max(mem_width // 8, 1)

    lines: list[str] = []

    # Pad wdata / rdata to mem_width if needed
    wdata_pad = mem_width - db_width
    rdata_pad = mem_width - qa_width

    if rdata_pad > 0:
        # declare intermediate wire for padded read data
        rdata_wire = f"mem_rd_data_{idx}"
        lines.append(f"wire [{mem_width - 1}:0] {rdata_wire};")
        rdata_conn = rdata_wire
    else:
        rdata_conn = qa_name + qa_range

    if wdata_pad > 0:
        wdata_conn = "{{" + str(wdata_pad) + "{1'b0}}, " + db_name + db_range + "}"
    else:
        wdata_conn = db_name + db_range

    lines.append(f"fpga_sdpram #(")
    lines.append(f"    .MEMDEPTH ({mem_depth}),")
    lines.append(f"    .MEMWIDTH ({mem_width}),")
    lines.append(f"    .BYTEWIDTH(8),")
    lines.append(f"    .ADDRWIDTH({addr_width}),")
    lines.append(f"    .MEMTYPE (\"block\" )")
    lines.append(f")")
    lines.append(f"mem_{idx}(")
    lines.append(f"    .wr_clk  ({clkb_name}),")
    lines.append(f"    .rd_clk  ({clka_name}),")
    lines.append(f"    .wr_addr ({ab_name}{ab_range}),")
    lines.append(f"    .rd_addr ({aa_name}{aa_range}),")
    lines.append(f"    .wr_en   (~{cenb_name}),")
    # Verilog replication: {BYTE_WIDTH{1'b1}} -> all write byte-lanes enabled
    lines.append("    .wr_we   ({" + str(byte_width) + "{1'b1}}),")
    lines.append(f"    .wr_data ({wdata_conn}),")
    lines.append(f"    .rd_en   (~{cena_name}),")
    lines.append(f"    .rd_data ({rdata_conn})")
    lines.append(f");")

    if rdata_pad > 0:
        if qa_width == 1:
            lines.append(f"assign {qa_name} = {rdata_wire}[0];")
        else:
            lines.append(f"assign {qa_name}{qa_range} = {rdata_wire}[{qa_width - 1}:0];")

    return lines


def _reduce_wem_mask(
    signal_name: str,
    src_width: int,
    byte_width: int,
    gwen_expr: str | None = None,
    bytelen: int = 8,
) -> str:
    """Reduce a per-bit WEM mask to per-byte ``ram_we``.

    In RTL wrapper convention, write-enable signals are **active-low**:
    ``wen[i] = 0`` means data bit *i* is write-enabled.  ``fpga_spram``
    uses ``ram_we`` which is **active-high per-byte-lane**: each bit enables
    one byte write when ``1``.

    * 1-bit source (global enable) -> invert + replicate to *byte_width*.
    * Multi-bit source (per-bit WEM mask matching data width) -> byte-wise
      NAND reduction: ``~(& wen[msb:lsb])`` for each byte slice.
    * If *gwen_expr* is given (an already-inverted ``~GWEN``), it gates
      every byte lane via ``&``.

    Returns a Verilog expression of the correct width without any trailing
    width annotation (the surrounding concat ``{}`` provides it).
    """
    if src_width == 1:
        # 1-bit global: just invert (once) and replicate
        expr = f"~{signal_name}"
        if gwen_expr:
            expr = f"{gwen_expr} & {expr}"
        return f"{{{byte_width}{{{expr}}}}}"

    # Multi-bit WEM mask -- reduce per-byte with NAND
    slices: list[str] = []
    lsb = 0
    for _ in range(byte_width):
        msb = lsb + bytelen - 1
        if msb >= src_width:
            msb = src_width - 1
        if msb == lsb:
            inner = f"~{signal_name}[{lsb}]"
        else:
            inner = f"~(&{signal_name}[{msb}:{lsb}])"
        if gwen_expr:
            inner = f"{gwen_expr} & {inner}"
        slices.append(inner)
        lsb = msb + 1
        if lsb >= src_width:
            break

    return "{" + ", ".join(reversed(slices)) + "}"


def _gen_ram_we(
    signals: dict[str, tuple[str, int, str]],
    byte_width: int,
) -> str:
    """Build the ``ram_we`` port connection for a memory block.

    Priority:
    1. **WEN present** -- it is a WEM write-enable-mask (active-low).
       Multi-bit masks are reduced from per-bit to per-byte.
       If GWEN is also present its ``~GWEN`` gates every byte lane.
    2. **No WEN, GWEN present** -- replicates ``~GWEN`` to *byte_width*.
    3. **Neither** -- all-zero.
    """
    wen = signals.get("wen")
    gwen = signals.get("gwen")

    # Build the optional GWEN gate (already inverted form)
    gwen_inverted: str | None = None
    if gwen is not None:
        gwen_inverted = "~" + gwen[0]  # ~GWEN -> active-high

    if wen is not None:
        wen_name, wen_width, _ = wen
        return _reduce_wem_mask(wen_name, wen_width, byte_width, gwen_inverted)
    elif gwen is not None:
        gwen_name, gwen_width, _ = gwen
        return _reduce_wem_mask(gwen_name, gwen_width, byte_width, None)
    else:
        return f"{{{byte_width}{{1'b0}}}}"


def _parse_port_list(text: str) -> list[tuple[str, int, str]]:
    """Extract (name, width, range_str) tuples from a Verilog port list."""
    ports: list[tuple[str, int, str]] = []
    pos = 0
    while pos < len(text):
        m = RE_PORT.search(text, pos)
        if not m:
            break
        name = m.group(5)
        msb_str = m.group(3)
        lsb_str = m.group(4)
        if msb_str is not None and lsb_str is not None:
            width = abs(int(msb_str) - int(lsb_str)) + 1
            range_str = f"[{msb_str}:{lsb_str}]"
        else:
            width = 1
            range_str = ""
        ports.append((name, width, range_str))
        pos = m.end()
        # Skip commas / whitespace
        while pos < len(text) and text[pos] in ",\t\n\r ":
            pos += 1
    return ports


def _classify_memory_ports(
    ports: list[tuple[str, int, str]],
) -> dict[int, dict[str, tuple[str, int, str]]]:
    """Group ports by memory instance index using naming conventions."""
    groups: dict[int, dict[str, tuple[str, int, str]]] = defaultdict(dict)
    for name, width, range_str in ports:
        for sig_type, pat in MEM_PORT_PATTERNS.items():
            if pat.search(name):
                # Extract trailing index number
                num_match = re.search(r"(\d+)$", name)
                idx = int(num_match.group(1)) if num_match else 0
                groups[idx][sig_type] = (name, width, range_str)
                break
    return dict(groups)


def _build_memory_port(
    idx: int,
    signals: dict[str, tuple[str, int, str]],
    is_rom: bool,
    file_path: Path,
) -> Optional[MemoryPort]:
    """Construct a :class:`MemoryPort` from classified signals."""

    # Required signals
    if "addr" not in signals or "clk" not in signals or "q" not in signals:
        logger.debug("Port %d in %s missing required signals (addr/clk/q), skipping", idx, file_path)
        return None

    addr_name, addr_width, addr_range = signals["addr"]
    clk_name, _, _ = signals["clk"]
    q_name, q_width, q_range = signals["q"]

    port = MemoryPort(
        index=idx,
        clk=clk_name,
        addr=addr_name + addr_range,
        addr_width=addr_width,
        mem_depth=1 << addr_width,
        rdata=q_name + q_range,
        rdata_width=q_width,
    )

    # Data
    if "data" in signals:
        d_name, d_width, d_range = signals["data"]
        port.wdata = d_name + d_range
        port.wdata_width = d_width

    # Memory enable
    if "cen" in signals:
        port.me = "~" + signals["cen"][0]
    elif "me" in signals:
        port.me = signals["me"][0]
    else:
        port.me = "1'b1"

    # Write enable -- priority: WEN (bitmask) > GWEN (global), both active-low
    port.ram_we = _gen_ram_we(signals, port.byte_width)

    # ROM data
    if is_rom:
        port.wdata = port.wdata or "rom_data"

    return port


# ---------------------------------------------------------------------------
# FPGA wrapper generation (mbist_wrap/rtl_v -> mbist_wrap/fpga_v)
# ---------------------------------------------------------------------------

def _is_uppercase(signals: dict) -> bool:
    """Return ``True`` if port naming uses uppercase convention.

    Examines the first character of ``clk``, ``addr``, ``q``, ``cen`` signal
    names; ``CLK_0`` -> uppercase, ``clk_0`` -> lowercase.
    """
    for sig_type in ("clk", "addr", "q", "cen"):
        if sig_type in signals:
            name = signals[sig_type][0]
            if name and name[0].isalpha():
                return name[0].isupper()
    return True  # default uppercase


def _build_wdata_name(signals: dict, idx: int) -> str:
    """Build the wdata port name from case convention: ``D_0`` or ``d_0``."""
    return f"{'D' if _is_uppercase(signals) else 'd'}_{idx}"


def _build_wen_name(signals: dict, idx: int) -> str:
    """Build the WEN port name from case convention: ``WEN_0`` or ``wen_0``."""
    return f"{'WEN' if _is_uppercase(signals) else 'wen'}_{idx}"


def _build_gwen_name(signals: dict, idx: int) -> str:
    """Build the GWEN port name from case convention: ``GWEN_0`` or ``gwen_0``."""
    return f"{'GWEN' if _is_uppercase(signals) else 'gwen'}_{idx}"


def _insert_port(module_header: str, direction: str, port_name: str, width: int) -> str:
    """Insert a port declaration before the closing ``);`` of a Verilog module header.

    Automatically adds a trailing comma to the last existing port line so the
    insertion is syntactically valid.

    Args:
        module_header: Original header from ``module`` keyword to ``);``.
        direction: ``"input"``, ``"output"``, or ``"inout"``.
        port_name: Signal name, e.g. ``WEN_0`` or ``D_0``.
        width: Bit width of the port (1 for a scalar, > 1 for a vector).

    Returns:
        Modified header with the new port inserted.
    """
    close = module_header.rfind(");")
    if close == -1:
        return module_header

    # --- Find the last port line before ); and add a trailing comma ---------
    before = module_header[:close]
    lines = before.split("\n")
    # Work backwards to find the last non-empty, non-comment line
    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].strip()
        if stripped and not stripped.startswith("//"):
            if not stripped.endswith(","):
                lines[i] = lines[i] + ","
            break
    before = "\n".join(lines)

    # --- Determine indentation from the last port line ----------------------
    indent = "  "  # default
    for line in reversed(lines):
        stripped = line.lstrip()
        if stripped.startswith(("input", "output", "inout")):
            indent = line[: len(line) - len(stripped)]
            break

    if width > 1:
        decl = f"{indent}{direction}  wire [{width - 1}:0]  {port_name}"
    else:
        decl = f"{indent}{direction}  wire  {port_name}"
    return before + "\n" + decl + "\n" + module_header[close:]


def _find_module_declaration(content: str):
    """Extract module name, full header text, and port-list text.

    Returns ``(module_name, module_header, port_list_text)`` or
    ``(None, None, None)`` on failure.
    """
    m = re.search(r"\bmodule\s+(\w+)", content)
    if not m:
        return None, None, None

    module_name = m.group(1)

    # Find the ); that closes the port list -- search from module keyword
    end_match = re.search(r"\)\s*;", content[m.start():])
    if not end_match:
        return None, None, None

    header_end = m.start() + end_match.end()
    module_header = content[m.start():header_end]

    # The port list is the last ( ... ) in the header -- work backwards
    close_paren = m.start() + end_match.start()
    depth = 0
    open_paren = -1
    for i in range(close_paren - 1, m.start(), -1):
        if content[i] == ")":
            depth += 1
        elif content[i] == "(":
            if depth == 0:
                open_paren = i
                break
            depth -= 1

    if open_paren == -1:
        return None, None, None

    port_list_text = content[open_paren + 1 : close_paren]
    return module_name, module_header, port_list_text


def _parse_ports_with_direction(
    port_list_text: str,
) -> list[dict]:
    """Parse a Verilog port list, returning each port's direction, name, width.

    Returns a list of dicts with keys: ``direction``, ``name``, ``width``,
    ``range_str``.
    """
    ports: list[dict] = []
    pos = 0
    while pos < len(port_list_text):
        m = RE_PORT.search(port_list_text, pos)
        if not m:
            break
        direction = m.group(1)
        msb_str = m.group(3)
        lsb_str = m.group(4)
        name = m.group(5)

        if msb_str is not None and lsb_str is not None:
            width = abs(int(msb_str) - int(lsb_str)) + 1
            range_str = f"[{msb_str}:{lsb_str}]"
        else:
            width = 1
            range_str = ""

        ports.append({
            "direction": direction,
            "name": name,
            "width": width,
            "range_str": range_str,
        })
        pos = m.end()
        # Skip commas / whitespace
        while pos < len(port_list_text) and port_list_text[pos] in ",\t\n\r ":
            pos += 1
    return ports


def generate_fpga_wrapper(
    wrapper_path: Path,
    output_dir: Path,
) -> Optional[Path]:
    """Generate a complete FPGA wrapper file from a memory-wrapper source.

    Reads the RTL wrapper from *wrapper_path*, extracts the module header and
    memory ports, then writes a same-named file to *output_dir* with:

    - The original module declaration (port list preserved verbatim).
    - ``fpga_spram`` instantiations for every memory port found.
      Memory blocks are identified by counting ``clk_N`` signals -- each
      distinct *N* suffix becomes one block, regardless of whether
      ``q_N`` is present in the port list.
    - Dummy wire declarations for any memory block missing its ``q`` output.
    - Default assignments (``'b0``) for non-memory output ports.

    Returns the path to the generated file, or ``None`` if the source could
    not be parsed or no memory ports were found.
    """
    try:
        content = wrapper_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.error("Cannot read %s: %s", wrapper_path, exc)
        return None

    # 1. Extract module declaration ------------------------------------------
    module_name, module_header, port_list_text = _find_module_declaration(content)
    if module_name is None:
        logger.warning("Cannot parse module declaration in %s", wrapper_path)
        return None

    # 2. Parse all ports with direction --------------------------------------
    all_ports = _parse_ports_with_direction(port_list_text)

    # 3. Classify signals by trailing index, then build ports per clk_N ------
    ports_for_classify = [(p["name"], p["width"], p["range_str"]) for p in all_ports]
    mem_groups = _classify_memory_ports(ports_for_classify)

    # --- Determine block count from clk_N / CLKA_N signals ------------------
    clk_indices: set[int] = set()
    for idx, signals in mem_groups.items():
        if "clk" in signals or "clka" in signals or "clkb" in signals:
            clk_indices.add(idx)

    if not clk_indices:
        logger.warning("No clk_* ports found in %s", wrapper_path)
        return None

    logger.info(
        "%s: found %d clk_N signal(s) -> %d memory block(s)",
        wrapper_path.name, len(clk_indices), len(clk_indices),
    )

    # 4. Build MemoryPort objects per block ----------------------------------
    is_rom = "rom" in wrapper_path.stem.lower()
    rom_wdata_ports: dict[int, tuple[str, int]] = {}  # idx -> (wdata_name, q_width)
    rom_wen_ports: dict[int, tuple[str, int, str]] = {}  # idx -> (wen_name, byte_width, gwen_name)
    memory_ports: list[MemoryPort] = []
    mem_signal_names: set[str] = set()
    dummy_wires: list[str] = []          # wire declarations for blocks missing q
    ecc_ram_we_wires: list[str] = []      # ram_we wires for ECC-split blocks
    ecc_split_blocks: list[str] = []      # Verilog for ECC-split blocks

    for idx in sorted(clk_indices):
        signals = mem_groups.get(idx, {})

        # Must have at least clk + addr (single-port) or aa/ab (dual-port)
        if "addr" not in signals and not _is_dual_port(signals):
            logger.debug("Block %d missing addr/aa/ab, skipping", idx)
            continue

        # --- Dual-port (u65-style: CLKA/CLKB, AA/AB, QA/DB) -------------------
        if _is_dual_port(signals):
            if "aa" not in signals or "ab" not in signals:
                logger.debug("Block %d missing aa/ab, skipping dual-port", idx)
                continue
            if "qa" not in signals or "db" not in signals:
                logger.debug("Block %d missing qa/db, skipping dual-port", idx)
                continue

            # Track signals consumed by sdpram instance
            for _sig_type, (name, _w, _rng) in signals.items():
                mem_signal_names.add(name)

            ecc_split_blocks.extend(
                f"  {line}" for line in _gen_sdpram_block(idx, signals)
            )
            logger.info(
                "  block %d: dual-port sdpram, addr=%d bits, data=%d bits",
                idx,
                max(signals["aa"][1], signals["ab"][1]),
                max(signals["qa"][1], signals["db"][1]),
            )
            continue  # skip single-port MemoryPort path

        # --- ROM ECC-split detection (no data/wen in RTL -- use q width) --------
        if is_rom and "q" in signals:
            _, q_width, q_range = signals["q"]
            ecc_info = _is_ecc_split(module_name, q_width)
            if ecc_info:
                data_bits, ecc_count, ecc_width, style = ecc_info

                # --- Determine WEN / GWEN / D port names from case convention -------
                wdata_name = _build_wdata_name(signals, idx)
                wen_name = _build_wen_name(signals, idx)
                gwen_name = _build_gwen_name(signals, idx)

                # --- ME expression (active-high) ----------------------------------
                if "cen" in signals:
                    me_expr = "~" + signals["cen"][0]
                elif "me" in signals:
                    me_expr = signals["me"][0]
                else:
                    me_expr = "1'b1"

                # --- Signal identities -------------------------------------------
                addr_name, addr_width, addr_range = signals["addr"]
                clk_name, _, _ = signals["clk"]
                q_name, _, _ = signals["q"]

                addr_full = addr_name + addr_range
                mem_depth = 1 << addr_width

                # --- ram_we wire (GWEN gates per-byte WEN mask) ----------------
                data_bytes = data_bits // 8
                ram_we_sig = f"ram_we_{idx}"
                ecc_ram_we_wires.append(
                    f"wire [{data_bytes - 1}:0] {ram_we_sig}"
                    f" = {{{data_bytes}{{~{gwen_name}}}}} & ~{wen_name};"
                )

                ecc_body = _gen_ecc_split_body(
                    block_idx=idx,
                    clk_name=clk_name,
                    addr_full=addr_full,
                    me_expr=me_expr,
                    ram_we_sig=ram_we_sig,
                    wdata_name=wdata_name,
                    rdata_name=q_name,
                    addr_width=addr_width,
                    mem_depth=mem_depth,
                    data_bits=data_bits,
                    ecc_count=ecc_count,
                    ecc_width=ecc_width,
                    ecc_we_expr=f"~{gwen_name}",
                )
                ecc_split_blocks.extend(ecc_body)

                # Track port names consumed
                for _sig_type, (name, _w, _rng) in signals.items():
                    mem_signal_names.add(name)

                # Register D, WEN, GWEN ports for header insertion
                rom_wdata_ports[idx] = (wdata_name, q_width)
                rom_wen_ports[idx] = (wen_name, data_bytes, gwen_name)

                logger.info(
                    "  block %d: ROM ECC split (%s) -> %d-bit data + %dx%d-bit ECC, D port %s",
                    idx, style, data_bits, ecc_count, ecc_width, wdata_name,
                )
                continue  # skip normal MemoryPort path

        # --- ECC-split detection (DMA / CAN / CPPE_CACHE) ----------------------
        data_sig = signals.get("data")
        if data_sig is not None and "wen" in signals and "q" in signals:
            _, data_width, _ = data_sig
            ecc_info = _is_ecc_split(module_name, data_width)
            if ecc_info:
                data_bits, ecc_count, ecc_width, style = ecc_info

                # --- WE expression (global write enable, active-high) ----------
                if "gwen" in signals:
                    we_expr = "~" + signals["gwen"][0]
                elif signals["wen"][1] == 1:
                    we_expr = "~" + signals["wen"][0]
                else:
                    we_expr = "1'b1"

                # --- ME expression (memory enable, active-high) -----------------
                if "cen" in signals:
                    me_expr = "~" + signals["cen"][0]
                elif "me" in signals:
                    me_expr = signals["me"][0]
                else:
                    me_expr = "1'b1"

                # --- Extract signal identities ----------------------------------
                wem_name, wem_width, _ = signals["wen"]
                addr_name, addr_width, addr_range = signals["addr"]
                clk_name, _, _ = signals["clk"]
                q_name, _, _ = signals["q"]
                d_name, _, _ = data_sig

                addr_full = addr_name + addr_range
                mem_depth = 1 << addr_width

                if style == "cache":
                    # --- Cache-style: fpga_spram + fpga_mem (no generate loop) --
                    ecc_body = _gen_cache_ecc_body(
                        block_idx=idx,
                        clk_name=clk_name,
                        addr_full=addr_full,
                        me_expr=me_expr,
                        we_expr=we_expr,
                        wem_name=wem_name,
                        wdata_name=d_name,
                        rdata_name=q_name,
                        addr_width=addr_width,
                        mem_depth=mem_depth,
                        data_bits=data_bits,
                        ecc_width=ecc_width,
                    )
                    ecc_split_blocks.extend(ecc_body)
                else:
                    # --- DMA/CAN-style: data spram + generate loop ECC ----------
                    chunks = _ecc_wem_chunks(
                        data_bits, ecc_count, ecc_width, wem_width,
                    )
                    ram_we_sig = f"ram_we_{idx}"
                    ecc_ram_we_wires.append(
                        _gen_ecc_ram_we_wire(idx, we_expr, wem_name, chunks)
                    )

                    ecc_body = _gen_ecc_split_body(
                        block_idx=idx,
                        clk_name=clk_name,
                        addr_full=addr_full,
                        me_expr=me_expr,
                        ram_we_sig=ram_we_sig,
                        wdata_name=d_name,
                        rdata_name=q_name,
                        addr_width=addr_width,
                        mem_depth=mem_depth,
                        data_bits=data_bits,
                        ecc_count=ecc_count,
                        ecc_width=ecc_width,
                    )
                    ecc_split_blocks.extend(ecc_body)

                # Track port names consumed by spram instances
                for _sig_type, (name, _w, _rng) in signals.items():
                    mem_signal_names.add(name)

                logger.info(
                    "  block %d: ECC split (%s) -> %d-bit data + %dx%d-bit ECC",
                    idx, style, data_bits, ecc_count, ecc_width,
                )
                continue  # skip normal MemoryPort for this block

        # --- Normal (non-ECC) MemoryPort path ----------------------------------

        addr_name, addr_width, addr_range = signals["addr"]
        clk_name, _, _ = signals["clk"]

        # --- rdata (q) -- may be absent; generate dummy wire if needed -------
        if "q" in signals:
            q_name, q_width, q_range = signals["q"]
        else:
            # No q_N port -> declare a local wire for ram_rdata
            q_width = signals.get("data", (None, addr_width, ""))[1] if "data" in signals else addr_width
            q_name = f"fpga_q_{idx}"
            q_range = f"[{q_width - 1}:0]" if q_width > 1 else ""
            dummy_wires.append(
                f"wire {q_range} {q_name};" if q_range
                else f"wire {q_name};"
            )

        port = MemoryPort(
            index=idx,
            clk=clk_name,
            addr=addr_name + addr_range,
            addr_width=addr_width,
            mem_depth=1 << addr_width,
            rdata=q_name + q_range,
            rdata_width=q_width,
        )

        # --- wdata (d) ------------------------------------------------------
        if "data" in signals:
            d_name, d_width, d_range = signals["data"]
            port.wdata = d_name + d_range
            port.wdata_width = d_width
        elif not is_rom:
            # No data port (unusual but handle gracefully)
            port.wdata = f"{{{port.rdata_width}{{1'b0}}}}"
            port.wdata_width = port.rdata_width

        # --- Memory enable (cen) --------------------------------------------
        if "cen" in signals:
            port.me = "~" + signals["cen"][0]
        elif "me" in signals:
            port.me = signals["me"][0]
        else:
            port.me = "1'b1"

        # --- Write enable -- priority: WEN (bitmask) > GWEN (global) ----------
        port.ram_we = _gen_ram_we(signals, port.byte_width)

        # --- ROM fix-up -----------------------------------------------------
        if is_rom:
            wdata_name = _build_wdata_name(signals, idx)
            wen_name = _build_wen_name(signals, idx)
            gwen_name = _build_gwen_name(signals, idx)
            port.wdata_width = port.rdata_width
            port.wdata = wdata_name + q_range
            port.ram_we = f"{{{port.byte_width}{{~{gwen_name}}}}} & ~{wen_name}"
            rom_wdata_ports[idx] = (wdata_name, port.rdata_width)
            rom_wen_ports[idx] = (wen_name, port.byte_width, gwen_name)

        memory_ports.append(port)

        # Track port names consumed by spram instances
        for _sig_type, (name, _w, _rng) in signals.items():
            mem_signal_names.add(name)

    # --- Insert ROM GWEN / WEN / wdata ports into module header ------------
    if rom_wen_ports:
        for idx in sorted(rom_wen_ports):
            wen_name, wen_width, gwen_name = rom_wen_ports[idx]
            module_header = _insert_port(module_header, "input", gwen_name, 1)
            module_header = _insert_port(module_header, "input", wen_name, wen_width)
    if rom_wdata_ports:
        for idx in sorted(rom_wdata_ports):
            wdata_name, wdata_width = rom_wdata_ports[idx]
            module_header = _insert_port(module_header, "input", wdata_name, wdata_width)

    if not memory_ports and not ecc_split_blocks:
        logger.warning("No usable memory blocks in %s", wrapper_path)
        return None

    # 5. Default assignments for non-memory outputs --------------------------
    default_assignments: list[str] = []
    for p in all_ports:
        if p["direction"] not in ("output", "inout"):
            continue
        if p["name"] in mem_signal_names:
            continue
        if p["width"] > 1:
            default_assignments.append(
                f"assign {p['name']} = {{{p['width']}{{1'b0}}}};"
            )
        else:
            default_assignments.append(f"assign {p['name']} = 1'b0;")

    # 6. Build output file ---------------------------------------------------
    lines: list[str] = []
    lines.append(f"// {wrapper_path.name} -- FPGA version (auto-generated)")
    lines.append(f"// Source: {wrapper_path}")
    lines.append(f"// Generator: fpga_core.memory")
    lines.append("")
    lines.append(module_header)

    if dummy_wires:
        lines.append("")
        lines.append("  // Dummy wires for blocks missing q output")
        for dw in dummy_wires:
            lines.append(f"  {dw}")

    if ecc_ram_we_wires:
        lines.append("")
        for rw in ecc_ram_we_wires:
            lines.append(f"  {rw}")

    if default_assignments:
        lines.append("")
        lines.append("  // Default assignments (non-memory ports)")
        for da in default_assignments:
            lines.append(f"  {da}")

    if ecc_split_blocks or memory_ports:
        lines.append("")
        lines.append("  // FPGA memory instantiations")

    if ecc_split_blocks:
        for es in ecc_split_blocks:
            lines.append(es)

    if memory_ports:
        for mp in memory_ports:
            lines.append("")
            for block_line in mp.to_spram_block():
                lines.append(f"  {block_line}")

    lines.append("")
    lines.append("endmodule")
    lines.append("")

    # 7. Write output --------------------------------------------------------
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / wrapper_path.name
    output_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Wrote FPGA wrapper: %s", output_path)
    return output_path
