#########################################################################################
# Engineer:         czz
# Date:             2025-03-18
# Version:          1.0
# Description: This script is used to generate Verilog register files from an Excel file.
#########################################################################################

import openpyxl
from copy import copy
import re
from datetime import datetime
import argparse
import os
import sys
from register_features import (SOFTWARE_WRITABLE, SUPPORTED_ACCESS, VERSION_FIELD_BITS, normalize_access,
                               parse_comb_group, parse_info_features, parse_interrupt_group,
                               validate_feature_specs, validate_interrupt_specs, validate_version_specs)
from wide_registers import (WIDE_ACCESS, is_wide_register, word_count, bus_word, read_bus_assignments,
                            emit_wide_declarations, emit_wide_decode, emit_wide_storage,
                            emit_wide_read_cases, emit_wide_array_read,
                            emit_wide_ram_declarations, emit_wide_ram)

NAME_TYPES = {'field': 'field', 'reg_field': 'reg_field', 'filed': 'field', 'reg_filed': 'reg_field'}


def parse_offset_address(expression):
    """Parse an offset cell; the new Excel format accepts a base address only."""
    value = str(expression).strip()
    if not re.fullmatch(r'0[xX][0-9a-fA-F]+', value):
        raise ValueError(f"Invalid offset {expression!r}; expected a hexadecimal base address such as 0x100")
    return value

def parse_repeat_expression(repeat_value, reg_name):
    """Parse repeat as '<count>*<step>', where count defines the table depth."""
    expression = str(repeat_value).strip()
    match = re.fullmatch(r'([1-9]\d*)\s*\*\s*(0[xX][0-9a-fA-F]+|\d+)', expression)
    if not match:
        raise ValueError(
            f"Invalid repeat expression {repeat_value!r} for register {reg_name!r}; "
            "expected <count>*<step>, for example 64*0x8"
        )

    repeat_count = int(match.group(1), 10)
    step = int(match.group(2), 0)
    if step <= 0:
        raise ValueError(f"Repeat address step of register {reg_name!r} must be positive")
    return repeat_count, step
class Register:
    def __init__(self):
        self.offset = ""
        self.var = ""
        self.var_step = ""
        self.reg_name = ""
        self.var_val= ""
        self.fields = []
        self.wr = ""

class Field:
    def __init__(self):
        self.comb_group = None
        self.word_slices = ()  # For each mapped address, (bus LSB, width) in packed bit order.
        self.bits = ""
        self.bits_size = ""
        self.name = ""
        self.sw_access = ""
        self.default = ""
        self.info = ""
        self.features = frozenset()
        self.int_group = None
        self.int_index = None

def format_array_port(direction, reg_keyword, width, name, depth, pack_array=False,
                      packed_range_width=None):
    """Format variable-register ports as unpacked or packed arrays."""
    if pack_array:
        if width == 1:
            packed_range = f"[{depth:02}:0]"
        else:
            packed_range = f"[{depth:02}:0][{width - 1:02}:0]"
        if packed_range_width is not None:
            packed_range = f"{packed_range:<{packed_range_width}}"
        if reg_keyword:
            return f"{direction} {reg_keyword}  {packed_range}  {name},"
        return f"{direction}       {packed_range}  {name},"

    if width == 1:
        if reg_keyword:
            return f"{direction} {reg_keyword}          {name}[{depth:02}:0],"
        return f"{direction}               {name}[{depth:02}:0],"
    if reg_keyword:
        return f"{direction} {reg_keyword}  [{width - 1:02}:0]  {name}[{depth:02}:0],"
    return f"{direction}       [{width - 1:02}:0]  {name}[{depth:02}:0],"

MODULE_PORT = re.compile(
    r"^(?P<decl>(?:input|output)(?: reg)?)\s+"
    r"(?:(?P<bit_range>(?:\[[^\]]+\])+)[ \t]+)?"
    r"(?P<name>[^\s,\[\]]+)(?P<array>(?:\[[^\]]+\])*),$"
)


def align_module_port_names(port_lines):
    """Align signal names in a module port list, including packed dimensions."""
    matched_ports = []
    for index, line in enumerate(port_lines):
        match = MODULE_PORT.match(line)
        if match:
            matched_ports.append((index, match))

    max_range_width = max(
        (len(match.group("bit_range") or "") for _, match in matched_ports),
        default=0,
    )
    for index, match in matched_ports:
        declaration = match.group("decl")
        bit_range = match.group("bit_range") or ""
        port_lines[index] = (
            f"{declaration:<12}{bit_range:<{max_range_width}}  {match['name']}{match['array']},"
        )


def render_instance_header(module_name, bus_port_lines, field_port_lines):
    """Declare field nets and connect every module port by name."""
    bus_ports = [MODULE_PORT.fullmatch(line) for line in bus_port_lines]
    field_ports = [MODULE_PORT.fullmatch(line) for line in field_port_lines]
    ports = bus_ports + field_ports
    if any(port is None for port in ports):
        raise ValueError(f'Cannot format instance header for {module_name}: invalid port declaration')

    code = [
        '//============================================================================',
        f'// {module_name} instance. Include inside the parent module.',
        '// Bus signals are supplied by the parent module.',
        '//============================================================================',
    ]
    if field_ports:
        range_width = max(len(port['bit_range'] or '') for port in field_ports)
        for port in field_ports:
            bit_range = port['bit_range'] or ''
            code.append(f"wire {bit_range:<{range_width}}  {port['name']}{port['array']};")
        code.append('')
    code.append(f'{module_name} u_{module_name} (')
    names = [port['name'] for port in ports]
    seen = set()
    for name in names:
        if name in seen:
            raise ValueError(f'Duplicate generated port name: {name}')
        seen.add(name)
    name_width = max(map(len, names))
    connections = [f'    .{name:<{name_width}} ({name})' for name in names]
    code.append(',\n'.join(connections))
    code.extend([');', ''])
    return '\n'.join(code)


def calculate_bit_width(bit_str):
    bit_str = str(bit_str)  # fix: ensure bit_str is a string
    parts = bit_str.split(':')
    if len(parts) == 1:
        _ = int(parts[0])  # Check if it is a valid integer
        return 1
        
    if len(parts) == 2:
        start = int(parts[0])
        end = int(parts[1])
        return abs(start - end) + 1 
            
    raise ValueError("format bits error: %s" % bit_str)

BUS_DATA_WIDTH = 32

def parse_field_bit_range(bit_str):
    """Parse and validate a field range against the generated 32-bit bus."""
    bit_str = str(bit_str).strip()
    parts = bit_str.split(':')
    if len(parts) == 1:
        start = end = int(parts[0])
    elif len(parts) == 2:
        start, end = map(int, parts)
    else:
        raise ValueError('format bits error: %s' % bit_str)

    if start < 0 or end < 0 or start >= BUS_DATA_WIDTH or end >= BUS_DATA_WIDTH:
        raise ValueError(
            f"Field bit range '{bit_str}' is outside supported range 0:{BUS_DATA_WIDTH - 1}"
        )

    return range(min(start, end), max(start, end) + 1)

def validate_default_value(field):
    """Validate default-value width and ensure known values fit the field."""
    default_str = str(field.default).strip()
    if default_str in ["'0", "'1"]:
        return

    match = re.fullmatch(r"(\d+)'([bBdDhHoO])([0-9a-fA-F_xXzZ?]+)", default_str)
    if match:
        default_width = int(match.group(1))
        if default_width != field.bits_size:
            raise ValueError(
                f"Default width mismatch in field '{field.name}' ({field.bits}): "
                f"expected {field.bits_size}, got {default_width} in '{default_str}'"
            )

        base = match.group(2).lower()
        digits = match.group(3).replace('_', '')
        allowed_digits = {
            'b': r'[01xXzZ?]+',
            'd': r'[0-9xXzZ?]+',
            'h': r'[0-9a-fA-FxXzZ?]+',
            'o': r'[0-7xXzZ?]+',
        }
        if not re.fullmatch(allowed_digits[base], digits):
            raise ValueError(f"Invalid default value '{default_str}' in field '{field.name}'")

        if not re.search(r'[xXzZ?]', digits):
            value = int(digits, {'b': 2, 'd': 10, 'h': 16, 'o': 8}[base])
            if value >= (1 << field.bits_size):
                raise ValueError(
                    f"Default value '{default_str}' exceeds width {field.bits_size} "
                    f"of field '{field.name}' ({field.bits})"
                )
        return

    try:
        value = int(default_str, 0)
    except ValueError:
        raise ValueError(f"Invalid default value '{default_str}' in field '{field.name}'")

    if value < 0 or value >= (1 << field.bits_size):
        raise ValueError(
            f"Default value '{default_str}' exceeds width {field.bits_size} "
            f"of field '{field.name}' ({field.bits})"
        )

def validate_register_bit_ranges(reg):
    """Reject invalid or overlapping field bit ranges within one register."""
    bit_owners = {}

    if is_wide_register(reg):
        if len(reg.fields) != 1:
            raise ValueError(f'Wide register {reg.reg_name!r} must contain exactly one field')
        field = reg.fields[0]
        if field.sw_access not in WIDE_ACCESS:
            raise ValueError(f'Wide field {field.name!r} only supports RW, RO, RAM_RW or RAM_RO')
        if tuple(int(part) for part in str(field.bits).split(':')) != (field.bits_size-1, 0):
            raise ValueError(f'Wide field {field.name!r} must use Bits={field.bits_size-1}:0')
        if field.sw_access not in RAM_ACCESS_TYPES:
            validate_default_value(field)
        return

    for field in reg.fields:
        bit_str = str(field.bits).strip()
        field_bits = parse_field_bit_range(bit_str)
        if field.sw_access not in RAM_ACCESS_TYPES | {'RCI'}:
            validate_default_value(field)
        overlaps = [(bit, bit_owners[bit]) for bit in field_bits if bit in bit_owners]
        if overlaps:
            overlap_bits = ', '.join(str(bit) for bit, _ in sorted(overlaps, reverse=True))
            overlap_fields = ', '.join(sorted({owner for _, owner in overlaps}))
            raise ValueError(
                f'Overlapping bit range in register {reg.reg_name!r}: '
                f'field {field.name!r} ({bit_str}) overlaps field(s) '
                f'{overlap_fields} at bit(s) {overlap_bits}'
            )

        for bit in field_bits:
            bit_owners[bit] = field.name

RAM_RW_ACCESS = 'RAM_RW'
RAM_RO_ACCESS = 'RAM_RO'
RAM_ACCESS_TYPES = {RAM_RW_ACCESS, RAM_RO_ACCESS}

def is_ram_register(reg):
    return bool(reg.fields) and all(field.sw_access == reg.fields[0].sw_access
                                    for field in reg.fields) and reg.fields[0].sw_access in RAM_ACCESS_TYPES

def is_ram_rw_register(reg):
    return is_ram_register(reg) and reg.fields[0].sw_access == RAM_RW_ACCESS

def is_ram_ro_register(reg):
    return is_ram_register(reg) and reg.fields[0].sw_access == RAM_RO_ACCESS

def validate_ram_register(reg):
    ram_fields = [field for field in reg.fields if field.sw_access in RAM_ACCESS_TYPES]
    if not ram_fields:
        return
    if not is_ram_register(reg):
        raise ValueError(f"RAM register {reg.reg_name!r} must use the same RAM access for every field")
    if reg.var is None or reg.var_step is None:
        raise ValueError(
            f"{ram_fields[0].sw_access} register {reg.reg_name!r} requires a repeat expression such as 5*0x4"
        )
    step = int(reg.var_step, 16)
    if step <= 0 or (step & (step - 1)):
        raise ValueError(
            f"{ram_fields[0].sw_access} register {reg.reg_name!r} requires a positive power-of-two address step"
        )


def default_binary_digits(field):
    """Expand a validated slice default to bits, preserving X/Z across word boundaries."""
    validate_default_value(field)
    width = field.bits_size
    literal = str(field.default).strip().lower()
    if literal in ("'0", "'1"):
        return literal[1] * width
    if "'" not in literal:
        return f'{int(literal, 0):0{width}b}'

    _, value = literal.split("'", 1)
    radix, digits = value[0], value[1:].replace('_', '').replace('?', 'z')
    if 'x' not in digits and 'z' not in digits:
        base = {'b': 2, 'o': 8, 'd': 10, 'h': 16}[radix]
        return f'{int(digits, base):0{width}b}'
    if radix == 'd':
        if digits in {'x', 'z'}:
            return digits * width
        raise ValueError(f'Invalid decimal default {field.default!r} on comb field {field.name!r}')

    digit_width = {'b': 1, 'o': 3, 'h': 4}[radix]
    bits = ''.join(digit * digit_width if digit in 'xz' else f'{int(digit, 16):0{digit_width}b}'
                   for digit in digits)
    pad = digits[0] if digits[0] in 'xz' else '0'
    return bits.rjust(width, pad)[-width:]


def combine_wide_registers(registers):
    """Normalize address-contiguous comb groups before the usual wide-field checks."""
    groups = {}
    for reg in registers:
        if len(reg.fields) > 1 and is_ram_register(reg):
            validate_register_bit_ranges(reg)
            markers = {parse_comb_group(f.info, reg.reg_name) for f in reg.fields}
            if len(markers) > 1:
                raise ValueError(f'RAM fields in {reg.reg_name!r} must share one comb group or all omit comb')
            ordered = sorted(reg.fields, key=lambda f: min(parse_field_bit_range(f.bits)))
            lanes = tuple((min(parse_field_bit_range(f.bits)), f.bits_size) for f in ordered)
            if markers == {None}:
                for field, lane in zip(ordered, lanes):
                    field.word_slices = ((lane,),)
                continue
            for part in ordered:
                if part.features or part.int_group is not None or part.name in VERSION_FIELD_BITS:
                    raise ValueError(f'Invalid feature or reserved field in RAM group: {part.name!r}')
            field = ordered[0]
            field.name = next(iter(markers))
            field.word_slices = (lanes,)
            field.bits_size = sum(size for _, size in lanes)
            field.bits = f'{field.bits_size - 1}:0'
            reg.fields = [field]
            groups.setdefault(field.name, []).append(reg)
            continue
        for field in reg.fields:
            group = parse_comb_group(field.info)
            if group is None:
                continue
            if len(reg.fields) != 1:
                raise ValueError(f'comb:{group} requires one field per register, including {reg.reg_name!r}')
            if field.int_group is not None or 'LOCK_GEN' in field.features or field.name in VERSION_FIELD_BITS:
                raise ValueError(f'comb:{group} cannot include interrupt, lock or version fields ({field.name!r})')
            groups.setdefault(group, []).append(reg)

    merged_slices = set()
    for group, members in groups.items():
        members.sort(key=lambda reg: int(reg.offset, 16))
        first = members[0]
        field = first.fields[0]
        field.comb_group = group
        if len(members) == 1:
            if not is_wide_register(first) and not field.word_slices:
                raise ValueError(f'comb:{group} requires multiple word slices or an existing wide field')
            continue

        base = int(first.offset, 16)
        access = field.sw_access
        width = 0
        defaults = []
        features = set()
        words = []
        for word, member in enumerate(members):
            part = member.fields[0]
            if int(member.offset, 16) != base + word * 4:
                raise ValueError(f'comb:{group} offsets must be consecutive 4-byte words')
            if part.sw_access != access or access not in WIDE_ACCESS:
                raise ValueError(f'comb:{group} slices must all use the same RW, RO, RAM_RW or RAM_RO access')
            if member.var is not None and (member.var_val, member.var_step) != (first.var_val, first.var_step):
                raise ValueError(f'comb:{group} Entry must match the lowest address slice or be blank')

            size = part.bits_size
            if size > 32:
                raise ValueError(f'comb:{group} slices must fit in a 32-bit word')
            bounds = tuple(int(bit) for bit in str(part.bits).split(':'))
            high, low = bounds[0], bounds[-1]
            if 0 <= low <= high < 32:
                bus_low = low
            elif high == low + size - 1 and low == width:
                bus_low = 0
            else:
                raise ValueError(f'comb:{group} slice {part.name!r} has an invalid bit range')
            words.append(part.word_slices[0] if part.word_slices else ((bus_low, size),))
            if access not in RAM_ACCESS_TYPES:
                defaults.append(default_binary_digits(part))
            width += size
            features.update(part.features)

        field.name = group
        field.bits = f'{width - 1}:0'
        field.bits_size = width
        field.features = frozenset(features)
        field.word_slices = tuple(words)
        if defaults:
            bits = ''.join(reversed(defaults))
            field.default = f"{width}'h{int(bits, 2):x}" if 'x' not in bits and 'z' not in bits else f"{width}'b{bits}"
        merged_slices.update(members[1:])

    return [reg for reg in registers if reg not in merged_slices]


def describe_address_owner(reg, index):
    """Return a readable name for one concrete register/table address."""
    kind = f"{reg.fields[0].sw_access} table" if is_ram_register(reg) else 'register'
    array_index = f'[{index}]' if reg.var is not None else ''
    return f"{kind} {reg.reg_name!r}{array_index}"

def validate_register_addresses(registers, module_size, addr_width):
    """Validate the complete address map after expanding register arrays."""
    bytes_per_register = BUS_DATA_WIDTH // 8
    if module_size <= 0:
        raise ValueError('Module size must be positive for address validation')

    max_bus_address = (1 << addr_width) - 1
    occupied_bytes = {}

    for reg in registers:
        base_address = int(reg.offset, 16)
        register_bytes = word_count(reg) * bytes_per_register if is_wide_register(reg) else bytes_per_register
        if reg.var is None:
            indices = [0]
            step = 0
        else:
            if reg.var_val < 0:
                raise ValueError(f"Variable {reg.var!r} for register {reg.reg_name!r} has a negative upper bound")
            step = int(reg.var_step, 16)
            if step <= 0:
                raise ValueError(f"Address step of register {reg.reg_name!r} must be positive")
            if is_wide_register(reg) and step < register_bytes:
                raise ValueError(f'Address step of register {reg.reg_name!r} must be at least {register_bytes} bytes')
            indices = range(reg.var_val + 1)

        for index in indices:
            address = base_address + index * step
            last_byte_address = address + register_bytes - 1
            owner = describe_address_owner(reg, index)

            if address % bytes_per_register:
                raise ValueError(
                    f"Address 0x{address:x} of {owner} is not {bytes_per_register}-byte aligned"
                )
            if last_byte_address >= module_size:
                raise ValueError(
                    f"Address range 0x{address:x}-0x{last_byte_address:x} of {owner} "
                    f"exceeds module size {module_size}B"
                )
            if last_byte_address > max_bus_address:
                raise ValueError(
                    f"Address range 0x{address:x}-0x{last_byte_address:x} of {owner} "
                    f"exceeds {addr_width}-bit address width"
                )

            for byte_address in range(address, last_byte_address + 1):
                previous = occupied_bytes.get(byte_address)
                if previous is not None:
                    previous_owner, previous_start = previous
                    raise ValueError(
                        f"Address overlap: {owner} at 0x{address:x} overlaps "
                        f"{previous_owner} at 0x{previous_start:x}"
                    )

            for byte_address in range(address, last_byte_address + 1):
                occupied_bytes[byte_address] = (owner, address)
def validate_generated_field_names(registers):
    """Reject collisions between logical fields, including expanded array elements."""
    owners = {}
    for reg in registers:
        for field in reg.fields:
            if field.name in owners:
                raise ValueError(f'Duplicate generated field name {field.name!r} in registers '
                                 f'{owners[field.name]!r} and {reg.reg_name!r}')
            owners[field.name] = reg.reg_name


def parse_excel(filename, parallel=False, module_name_override=None, name_type='field'):
    if name_type not in NAME_TYPES:
        raise ValueError(f'Invalid name_type {name_type!r}; expected field or reg_field')
    use_reg_prefix = NAME_TYPES[name_type] == 'reg_field'
    wb = openpyxl.load_workbook(filename)
    if not wb.worksheets:
        raise ValueError('Register description file does not contain a worksheet')

    ws = wb.worksheets[0]
    module_info = {}
    registers = []

    header_row_number = None
    header_columns = {}
    for row_number, row in enumerate(ws.iter_rows(values_only=True), start=1):
        normalized_headers = [str(value).strip().lower() if value is not None else '' for value in row]
        if 'offset' not in normalized_headers:
            continue
        header_row_number = row_number
        for index, header in enumerate(normalized_headers):
            if not header:
                continue
            if header in header_columns:
                raise ValueError(f"Duplicate column header {header!r} in row {header_row_number}")
            header_columns[header] = index
        break

    if header_row_number is None:
        raise ValueError("Invalid register description file format. 'offset' column not found.")

    required_columns = {'offset', 'repeat', 'reg_name', 'bits', 'field', 'sw_access', 'default'}
    missing_columns = sorted(required_columns - set(header_columns))
    if missing_columns:
        raise ValueError(f"Register description is missing required column(s): {', '.join(missing_columns)}")

    # Module metadata occupies the rows above the register-table header.  Read the
    # first non-empty value after the key so an inserted register-table column does
    # not change the metadata format.
    metadata_keys = {'module', 'owner', 'size', 'base_addr', 'addr_width', 'data_width', 'cfg_interface'}
    for row in ws.iter_rows(max_row=header_row_number - 1, values_only=True):
        if not row or row[0] is None:
            continue
        key = str(row[0]).strip()
        if key not in metadata_keys:
            continue
        value = next((cell for cell in row[1:] if cell is not None and str(cell).strip() != ''), None)
        if value is not None:
            module_info[key] = value

    if not module_info.get('module'):
        raise ValueError("Module name not found in the 'module' metadata row")
    if module_name_override:
        module_info['module'] = module_name_override
    elif str(module_info['module']) not in filename:
        print(
            f"Warning: Module name '{module_info['module']}' does not match filename '{filename}'. "
            'Changing module name to match filename.'
        )
        module_info['module'] = os.path.splitext(os.path.basename(filename))[0]

    module_size_str = str(module_info.get('size', '')).strip()
    if not module_size_str:
        raise ValueError("Module size not found in the 'size' metadata row")
    if module_size_str.upper().endswith('KB'):
        module_size = int(module_size_str[:-2]) * 1024
    elif module_size_str.upper().endswith('B'):
        module_size = int(module_size_str[:-1])
    else:
        module_size = int(module_size_str, 0)

    if 'addr_width' not in module_info:
        raise ValueError("Address width not found in the 'addr_width' metadata row")
    addr_width = int(module_info['addr_width'])
    cfg_interface = str(module_info.get('cfg_interface', 'regbus')).strip().lower()
    if cfg_interface not in {'regbus', 'apb'}:
        raise ValueError(f"Unsupported cfg_interface {cfg_interface!r}; expected 'regbus' or 'apb'")
    module_info['cfg_interface'] = cfg_interface

    def cell_value(row, column_name):
        column_index = header_columns[column_name]
        return row[column_index] if column_index < len(row) else None

    def finalize_register(reg):
        validate_ram_register(reg)
        validate_register_bit_ranges(reg)
        sw_writable = any(field.sw_access in SOFTWARE_WRITABLE for field in reg.fields)
        reg.wr = 'w' if sw_writable else 'r'

    current_reg = None
    omitted_w1s = False
    reg_name_set = set()
    field_name_set = set()

    for row_number, row in enumerate(ws.iter_rows(min_row=header_row_number + 1, values_only=True), start=header_row_number + 1):
        offset_value = cell_value(row, 'offset')
        if offset_value is not None and str(offset_value).strip() != '':
            offset = parse_offset_address(offset_value)
            reg_name = cell_value(row, 'reg_name')
            if reg_name is None or str(reg_name).strip() == '':
                raise ValueError(f'Register name not found in row {row_number}')
            reg_name = str(reg_name).strip()

            repeat_value = cell_value(row, 'repeat')
            has_repeat = repeat_value is not None and str(repeat_value).strip() != ''
            if has_repeat:
                repeat_count, repeat_step = parse_repeat_expression(repeat_value, reg_name)

            if reg_name in reg_name_set:
                raise ValueError(f'Duplicate register name found: {reg_name}')
            reg_name_set.add(reg_name)

            if current_reg and (current_reg.fields or not omitted_w1s):
                registers.append(current_reg)

            current_reg = Register()
            omitted_w1s = False
            current_reg.offset = offset[2:]
            current_reg.reg_name = reg_name
            if has_repeat:
                # The Excel repeat column replaces the former offset variable.
                # ``var`` remains an internal array marker and is only used for
                # generated-loop naming in parallel mode.
                current_reg.var = 'i'
                current_reg.var_step = hex(repeat_step)[2:]
                current_reg.var_val = repeat_count - 1
            else:
                current_reg.var = None
                current_reg.var_step = None
                current_reg.var_val = None
        bits_value = cell_value(row, 'bits')
        sw_access = normalize_access(cell_value(row, 'sw_access'))
        if sw_access == 'W1S' and current_reg is not None:
            omitted_w1s = True
            continue
        if bits_value is not None and str(bits_value).strip() != '':
            if current_reg is None:
                raise ValueError(f'Field is defined before a register in row {row_number}')
            field_name = cell_value(row, 'field')
            if field_name is None or str(field_name).strip() == '' or not sw_access:
                raise ValueError(f'One or more required field columns are missing in row {row_number}')

            field = Field()
            field.bits = bits_value
            field.bits_size = calculate_bit_width(bits_value)
            field.name = str(field_name).strip()
            field_key = (current_reg.reg_name, field.name) if use_reg_prefix else field.name
            if field_key in field_name_set:
                raise ValueError(f'Duplicate field name {field.name!r} in register {current_reg.reg_name!r}')
            field_name_set.add(field_key)
            field.sw_access = sw_access
            if field.sw_access not in SUPPORTED_ACCESS:
                raise ValueError(f'Invalid sw_access value: {field.sw_access}')
            field.default = cell_value(row, 'default')
            field.info = cell_value(row, 'info') if 'info' in header_columns else ''
            field.features = parse_info_features(field.info)
            field.int_group = parse_interrupt_group(field.info)
            if field.sw_access not in RAM_ACCESS_TYPES | {'RCI'} and field.default is None:
                raise ValueError(f'Default value not found for field {field.name!r}')
            current_reg.fields.append(field)

    if current_reg and (current_reg.fields or not omitted_w1s):
        registers.append(current_reg)

    registers = combine_wide_registers(registers)
    for reg in registers:
        finalize_register(reg)

    validate_register_addresses(registers, module_size=module_size, addr_width=addr_width)
    validate_version_specs(
        (field.name, field.sw_access, field.bits, reg.var is not None)
        for reg in registers for field in reg.fields
    )
    if use_reg_prefix:
        for reg in registers:
            for field in reg.fields:
                # The version fields are reserved names used for Excel writeback and readback.
                if field.name in VERSION_FIELD_BITS:
                    continue
                name = field.comb_group or f'{reg.reg_name}_{field.name}'
                if name in VERSION_FIELD_BITS:
                    raise ValueError(f'Generated field name {name!r} conflicts with a reserved version field')
                if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*', name):
                    raise ValueError(f'Invalid generated field name {name!r}; expected a Verilog identifier')
                field.name = name
    validate_generated_field_names(registers)
    validate_feature_specs(
        (field.name, field.sw_access, field.bits_size, reg.var is not None, field.features)
        for reg in registers for field in reg.fields
    )
    collect_interrupt_groups(registers)

    if parallel == True:
        ram_tables = [reg for reg in registers if is_ram_register(reg)]
        if ram_tables:
            table_names = ', '.join(reg.reg_name for reg in ram_tables)
            print(
                f"\033[33mWarning: -p does not expand RAM tables ({table_names}); "
                "they are generated as RAM interfaces.\033[0m",
                file=sys.stderr,
            )

        expanded_registers = []
        for reg in registers:
            if reg.var is not None and not is_ram_register(reg):
                for i in range(reg.var_val + 1):
                    new_reg = Register()
                    new_reg.offset = hex(int(reg.offset, 16) + i * int(reg.var_step, 16))[2:]
                    new_reg.var_step = None
                    new_reg.var = None
                    new_reg.var_val = None
                    new_reg.reg_name = f"{reg.var}{i}_{reg.reg_name}"
                    new_reg.wr = reg.wr
                    for field in reg.fields:
                        new_field = Field()
                        new_field.bits = field.bits
                        new_field.word_slices = field.word_slices
                        new_field.bits_size = field.bits_size
                        new_field.name = f"{reg.var}{i}_{field.name}"
                        new_field.sw_access = field.sw_access
                        new_field.default = field.default
                        new_field.info = field.info
                        new_field.features = field.features
                        new_field.int_group = field.int_group
                        new_field.int_index = i if field.int_group is not None else None
                        new_reg.fields.append(new_field)
                    expanded_registers.append(new_reg)
            else:
                expanded_registers.append(reg)
        expanded_registers.sort(key=lambda reg: int(reg.offset, 16))
        registers = expanded_registers
        validate_generated_field_names(registers)
    return module_info, registers
def collect_interrupt_groups(registers):
    return validate_interrupt_specs(
        (field.int_group, field.int_index, field.name, field.sw_access, field.bits_size,
         reg.var_val + 1 if reg.var is not None else None, field.features)
        for reg in registers for field in reg.fields
    )


def is_internal_field(field):
    return ('LOCK_GEN' in field.features or
            (field.name == 'reg_version' and field.sw_access == 'RO') or
            (field.int_group is not None and field.sw_access in {'RW', 'W1P'}))


EXTENDED_ACCESS = {'EVENT', 'ONE_SHOT', 'RWW', 'CNT', 'RCNT'}


def emit_extended_storage(code, reg, field, addr_width, write_allowed, test_field=None):
    """Emit identical masked-write and hardware-priority rules for scalars and arrays."""
    code.append('//============================================================================')
    code.append(f"// {field.name} addr:{addr_width}'h{reg.offset} type:{field.sw_access} bits:[{field.bits}] default:{field.default}")
    code.append('//============================================================================')
    suffix = '[i]' if reg.var is not None else ''
    if reg.var is not None:
        code.append('generate')
        code.append(f'    for(i = 0; i <= {reg.var_val}; i = i + 1) begin: wr_field_{field.name}')
    body_start = len(code)
    value = field.name + suffix
    enable = f'wr_en_{reg.reg_name}{suffix}'
    if write_allowed:
        enable = f'({enable} & autoreg_write_allowed)'
    data = f'wr_data[{field.bits}] & msk[{field.bits}]'
    merged = f'({value} & ~msk[{field.bits}]) | ({data})'
    code.append('always @(posedge clk or negedge rst_n) begin')
    code.append('    if (!rst_n)')
    code.append(f'        {value} <= {field.default};')
    code.append('    else begin')
    if field.sw_access == 'EVENT':
        set_value = f'{field.name}_hw_set{suffix}'
        if test_field is not None:
            set_value += f' | {test_field}{suffix}'
            code.append('        // Hardware and software-test set take priority over software clear')
        else:
            code.append('        // Hardware set takes priority on each bit')
        code.append(f"        if ({enable} == 1'b1)")
        code.append(f'            {value} <= ({value} & ~({data})) | {set_value};')
        code.append('        else')
        code.append(f'            {value} <= {value} | {set_value};')
    elif field.sw_access == 'ONE_SHOT':
        clear = f'{field.name}_hw_clr{suffix}'
        code.append('        // Hardware clear takes priority on each bit')
        code.append(f"        if ({enable} == 1'b1)")
        code.append(f'            {value} <= ({value} | ({data})) & ~{clear};')
        code.append('        else')
        code.append(f'            {value} <= {value} & ~{clear};')
    elif field.sw_access == 'RWW':
        code.append(f"        if ({field.name}_hw_en{suffix} == 1'b1)")
        code.append(f'            {value} <= {field.name}_hw_val{suffix};')
        code.append(f"        else if ({enable} == 1'b1)")
        code.append(f'            {value} <= {merged};')
    else:
        code.append('        // An effective software write takes priority over hardware increment')
        code.append(f'        if (({enable}) && (|msk[{field.bits}]))')
        code.append(f'            {value} <= {merged};')
        step = f'{field.name}_hw_inc_val{suffix}'
        next_value = f'{value} + {step}'
        if field.sw_access == 'CNT':
            # The unsigned complement is the remaining distance to saturation.
            next_value = f"({step} > ~{value}) ? {{{field.bits_size}{{1'b1}}}} : ({next_value})"
        code.append(f'        else if ({field.name}_hw_inc{suffix})')
        code.append(f'            {value} <= {next_value};')
    code.append('    end')
    code.append('end')
    if reg.var is not None:
        code[body_start:] = ['        ' + line if line else '' for line in code[body_start:]]
        code.append('    end')
        code.append('endgenerate')
    code.append('')


def emit_parity_storage(code, reg, field, write_allowed):
    """Store independent even parity, updating only on accepted masked writes."""
    code.append('')
    code.append('//============================================================================')
    code.append(f'// {field.name} register write and even parity')
    code.append('//============================================================================')
    if reg.var is not None:
        code.append('generate')
        code.append(f'    for(i = 0; i <= {reg.var_val}; i = i + 1) begin: wr_parity_field_{field.name}')
    body_start = len(code)
    indices = ['i'] if reg.var is not None else [None]
    for index in indices:
        suffix = f'[{index}]' if index is not None else ''
        value = f'{field.name}{suffix}'
        next_value = f'{field.name}_next{suffix}'
        parity = f'{field.name}_parity{suffix}'
        enable = f'wr_en_{reg.reg_name}{suffix}'
        if write_allowed and 'LOCK_GEN' not in field.features:
            enable += ' & autoreg_write_allowed'
        code.append(f'assign {next_value} = ({value} & ~msk[{field.bits}]) | (wr_data[{field.bits}] & msk[{field.bits}]);')
        code.append('always @(posedge clk or negedge rst_n) begin')
        code.append('    if (!rst_n) begin')
        code.append(f'        {value} <= {field.default};')
        code.append(f'        {parity} <= ^({field.default});')
        code.append(f'    end else if (({enable}) && (|msk[{field.bits}])) begin')
        code.append(f'        {value} <= {next_value};')
        code.append(f'        {parity} <= ^{next_value};')
        code.append('    end')
        code.append('end')
        code.append('')
        code.append('// Registered parity error; the safety island handles aggregation')
        code.append('always @(posedge clk or negedge rst_n) begin')
        code.append('    if (!rst_n)')
        code.append(f"        parity_err_{field.name}{suffix} <= 1'b0;")
        code.append('    else')
        code.append(f'        parity_err_{field.name}{suffix} <= (^{value}) ^ {parity};')
        code.append('end')
    if reg.var is not None:
        code[body_start:] = ['        ' + line if line else '' for line in code[body_start:]]
        code.append('    end')
        code.append('endgenerate')
    code.append('')


def generate_verilog(module_info, registers, filename, pack_array=False, table_pending=False):
    """Return module RTL for callers that do not write the instance header."""
    verilog, _ = generate_verilog_with_instance(module_info, registers, filename, pack_array, table_pending)
    return verilog


def generate_verilog_with_instance(module_info, registers, filename, pack_array=False, table_pending=False):
    """Render the module and its instance header from the same port list."""
    now = datetime.now()
    code = []
    # Address validation uses the original register. Each independent RAM field
    # then uses the ordinary one-port emitter with its own bus bit mapping.
    ports = []
    independent = set()
    for reg in registers:
        if is_ram_register(reg) and len(reg.fields) > 1:
            for field in reg.fields:
                port = copy(reg)
                port.fields = [field]
                ports.append(port)
                independent.add(field.name)
        else:
            ports.append(reg)
    registers = ports
    
    _addr_width = int(module_info.get('addr_width', '12'))
    cfg_interface = str(module_info.get('cfg_interface', 'regbus')).strip().lower()
    is_apb = cfg_interface == 'apb'
    if table_pending and not is_apb:
        raise ValueError('--table_pending requires an APB configuration interface')
    ram_regs = [reg for reg in registers if is_ram_register(reg)]
    has_ram = bool(ram_regs)
    interrupt_groups = collect_interrupt_groups(registers)
    interrupt_tests = {members['EVENT'][0]: members['W1P'][0]
                       for members in interrupt_groups.values()}
    for reg in registers:
        for field in reg.fields:
            if field.sw_access == 'WO':
                print(f"\033[33mWarning: WO field {field.name!r} in register {reg.reg_name!r} is write-only; reads return zero.\033[0m", file=sys.stderr)
    validate_feature_specs(
        (field.name, field.sw_access, field.bits_size, reg.var is not None, field.features)
        for reg in registers for field in reg.fields
    )
    lock_field = next((field for reg in registers for field in reg.fields
                       if 'LOCK_GEN' in field.features), None)
    parity_fields = [(reg, field) for reg in registers for field in reg.fields
                     if 'PARITY_GEN' in field.features]
    if interrupt_groups or any(field.sw_access in EXTENDED_ACCESS for reg in registers for field in reg.fields):
        generated_names = {members['EVENT'][0] + '_irq' for members in interrupt_groups.values()}
        suffixes = {'EVENT': ('hw_set',), 'ONE_SHOT': ('hw_clr',),
                    'CNT': ('hw_inc', 'hw_inc_val'), 'RCNT': ('hw_inc', 'hw_inc_val'),
                    'RWW': ('hw_en', 'hw_val'),
                    'RC': ('hw_en', 'hw_val'), 'RCI': ('hw_clc',)}
        for reg in registers:
            for field in reg.fields:
                generated_names.update(f'{field.name}_{suffix}' for suffix in suffixes.get(field.sw_access, ()))
        collisions = generated_names & {field.name for reg in registers for field in reg.fields}
        if collisions:
            raise ValueError('Field name conflicts with generated interrupt/hardware signal(s): ' + ', '.join(sorted(collisions)))
    if lock_field or parity_fields:
        generated_names = {'autoreg_write_allowed'}
        for _, field in parity_fields:
            generated_names.update(f'{field.name}_{suffix}' for suffix in ('parity', 'next'))
            generated_names.add(f'parity_err_{field.name}')
        collisions = generated_names & {field.name for reg in registers for field in reg.fields}
        if collisions:
            raise ValueError('Field name conflicts with generated safety signal(s): ' + ', '.join(sorted(collisions)))
    ram_select_signal = " | ".join(f"{reg.fields[0].name}_sel" for reg in ram_regs)
    # Keep packed-array port names in one column even when their dimensions differ.
    packed_range_width = None
    if pack_array:
        packed_ranges = []
        for reg in registers:
            if reg.var is not None and not is_ram_register(reg):
                for field in reg.fields:
                    if field.sw_access in SUPPORTED_ACCESS - RAM_ACCESS_TYPES:
                        if field.bits_size == 1:
                            packed_ranges.append(f"[{reg.var_val:02}:0]")
                        else:
                            packed_ranges.append(
                                f"[{reg.var_val:02}:0][{field.bits_size - 1:02}:0]"
                            )
        packed_range_width = max((len(item) for item in packed_ranges), default=0)
    # Header
    header_separator = "//------------------------------------------------------------------------------"
    code.append(header_separator)
    code.append(f"// Filename         : {filename}.v")
    code.append(f"// Author           : {module_info.get('owner', 'unknown')}")
    code.append(f"// Created          : {now.strftime('%Y-%m-%d %H:%M:%S')}")
    code.append( "// Description      : This file is auto generated by gen_reg.py script. Not edit by hand")
    code.append(f"// addr_width       : {_addr_width}")
    code.append(f"// bus_type         : {cfg_interface}")
    code.append(f"// base_addr        : {module_info.get('base_addr', '0')}")
    code.append(header_separator + "\n")    
    # Module declaration
    code.append(f"module {module_info['module']} (")
    bus_port_start = len(code)
    if is_apb:
        code.append( "input               pclk,")
        code.append( "input               presetn,")
        code.append( "input               psel,")
        code.append( "input               penable,")
        code.append( "input               pwrite,")
        code.append(f"input       [{_addr_width-1}:0]  paddr,")
        code.append( "input       [31:0]  pwdata,")
        code.append( "output      [31:0]  prdata,")
        code.append( "output              pready,")
        code.append( "output              pslverr,")
    else:
        code.append( "input               clk,")
        code.append( "input               rst_n,")
        code.append(f"input       [{_addr_width-1}:0]  reg_addr,")
        code.append( "input               wr_en,")
        code.append( "input               rd_en,")
        code.append( "input       [3 :0]  wr_msk,")
        code.append( "input       [31:0]  wr_data,")
        code.append("output      [31:0]  rd_data," if has_ram else "output reg  [31:0]  rd_data,")
    field_port_start = len(code)
    # Signals
    for reg in registers:
        if reg.var is not None:# Variable registers
            if is_ram_register(reg):
                field = reg.fields[0]
                ram_addr_width = max(1, reg.var_val.bit_length())
                code.append(f"output              {field.name}_en,")
                if field.sw_access == RAM_RW_ACCESS:
                    code.append(f"output              {field.name}_we,")
                if ram_addr_width == 1:
                    code.append(f"output              {field.name}_addr,")
                else:
                    code.append(f"output      [{ram_addr_width-1:02}:0]  {field.name}_addr,")
                if field.sw_access == RAM_RW_ACCESS:
                    code.append(f"output      [{field.bits_size-1:02}:0]  {field.name}_wdata,")
                    code.append(f"output      [{field.bits_size-1:02}:0]  {field.name}_wmask,")
                code.append(f"input       [{field.bits_size-1:02}:0]  {field.name}_rdata,")
                if table_pending:
                    code.append(f"input               {field.name}_ready,")
                continue
            for field in reg.fields:
                if is_internal_field(field):
                    continue
                if field.sw_access in ("RW", "WO", "W1P"):
                    code.append(format_array_port("output", "reg", field.bits_size, field.name, reg.var_val, pack_array, packed_range_width))
                elif field.sw_access in ("RC", "RWW"):
                    code.append(format_array_port("input", "", 1, f"{field.name}_hw_en", reg.var_val, pack_array, packed_range_width))
                    code.append(format_array_port("input", "", field.bits_size, f"{field.name}_hw_val", reg.var_val, pack_array, packed_range_width))
                    code.append(format_array_port("output", "reg", field.bits_size, field.name, reg.var_val, pack_array, packed_range_width))
                elif field.sw_access in ('EVENT', 'ONE_SHOT', 'CNT', 'RCNT'):
                    suffix = {'EVENT': 'hw_set', 'ONE_SHOT': 'hw_clr', 'CNT': 'hw_inc', 'RCNT': 'hw_inc'}[field.sw_access]
                    hw_width = 1 if field.sw_access in ('CNT', 'RCNT') else field.bits_size
                    code.append(format_array_port('input', '', hw_width, f'{field.name}_{suffix}', reg.var_val, pack_array, packed_range_width))
                    if field.sw_access in ('CNT', 'RCNT'):
                        code.append(format_array_port('input', '', field.bits_size, f'{field.name}_hw_inc_val', reg.var_val, pack_array, packed_range_width))
                    code.append(format_array_port('output', 'reg', field.bits_size, field.name, reg.var_val, pack_array, packed_range_width))
                elif field.sw_access == "RCI":
                    code.append(format_array_port("output", "reg", 1, f"{field.name}_hw_clc", reg.var_val, pack_array, packed_range_width))
                    code.append(format_array_port("input", "", field.bits_size, field.name, reg.var_val, pack_array, packed_range_width))
                elif field.sw_access == "RO":
                    code.append(format_array_port("input", "", field.bits_size, field.name, reg.var_val, pack_array, packed_range_width))
        else:# Non-variable registers                        
            for field in reg.fields:
                if is_internal_field(field):
                    continue
                if field.sw_access in ("RW", "WO", "W1P"): 
                    if field.bits_size == 1:
                        code.append(f"output reg          {field.name},")
                    else:
                        code.append(f"output reg  [{field.bits_size-1:02d}:0]  {field.name},")
                elif field.sw_access in ("RC", "RWW"):
                    if field.bits_size == 1:
                        code.append(f"input               {field.name}_hw_en,")
                        code.append(f"input               {field.name}_hw_val,")
                        code.append(f"output reg          {field.name},")
                    else:
                        code.append(f"input               {field.name}_hw_en,")
                        code.append(f"input       [{field.bits_size-1:02}:0]  {field.name}_hw_val,")
                        code.append(f"output reg  [{field.bits_size-1:02}:0]  {field.name},")
                elif field.sw_access in ('EVENT', 'ONE_SHOT', 'CNT', 'RCNT'):
                    suffix = {'EVENT': 'hw_set', 'ONE_SHOT': 'hw_clr', 'CNT': 'hw_inc', 'RCNT': 'hw_inc'}[field.sw_access]
                    width = f'[{field.bits_size-1:02}:0]' if field.bits_size > 1 else ''
                    hw_width = '' if field.sw_access in ('CNT', 'RCNT') else width
                    code.append(f'input       {hw_width:<6}  {field.name}_{suffix},')
                    if field.sw_access in ('CNT', 'RCNT'):
                        code.append(f'input       {width:<6}  {field.name}_hw_inc_val,')
                    code.append(f'output reg  {width:<6}  {field.name},')
                elif field.sw_access in ("RO", "RCI"):
                    if field.sw_access == "RCI":
                        code.append(f"output reg          {field.name}_hw_clc,")
                    if field.bits_size == 1:
                        code.append(f"input               {field.name},")
                    else:
                        code.append(f"input       [{field.bits_size-1:02}:0]  {field.name},")
    
    for members in interrupt_groups.values():
        event_name, _, depth = members['EVENT']
        if depth is None:
            code.append(f'output              {event_name}_irq,')
        else:
            code.append(format_array_port('output', '', 1, f'{event_name}_irq', depth - 1, pack_array, packed_range_width))

    for reg, field in parity_fields:
        if reg.var is not None:
            code.append(format_array_port('output', 'reg', 1, f'parity_err_{field.name}', reg.var_val, pack_array, packed_range_width))
        else:
            code.append(f'output reg          parity_err_{field.name},')

    instance_header = render_instance_header(module_info['module'],
                                             code[bus_port_start:field_port_start],
                                             code[field_port_start:])
    align_module_port_names(code)
    code[-1] = code[-1].rstrip(',')  # Remove last comma
    code.append(");\n")
    if is_apb:
        code.append("//============================================================================")
        code.append("// regbus to apb trans")
        code.append("//============================================================================")
        code.append("wire           clk;")
        code.append("wire           rst_n;")
        code.append(f"wire [{_addr_width-1}:0]    reg_addr;")
        code.append("wire           wr_en;")
        code.append("wire           rd_en;")
        if table_pending and has_ram:
            code.append("wire           table_rd_en;")
        code.append("wire [3 :0]    wr_msk;")
        code.append("wire [31:0]    wr_data;")
        code.append("wire [31:0]    rd_data;" if has_ram else "reg  [31:0]    rd_data;")
        code.append("")
        code.append("assign clk      = pclk;")
        code.append("assign rst_n    = presetn;")
        code.append("assign reg_addr = paddr;")
        code.append("assign wr_en    = psel & penable & pwrite;")
        code.append("assign rd_en    = psel & ~penable & ~pwrite;")
        if table_pending and has_ram:
            code.append("assign table_rd_en = psel & ~pwrite;")
        code.append("assign wr_msk   = 4'b1111;")
        code.append("assign wr_data  = pwdata;")
        code.append("assign prdata   = rd_data;")
        if table_pending and has_ram:
            ready_terms = [
                f"(~{reg.fields[0].name}_en | {reg.fields[0].name}_ready)"
                for reg in ram_regs
            ]
            code.append(f"assign pready   = {' & '.join(ready_terms)};")
        else:
            code.append("assign pready   = 1'b1;")
        code.append("assign pslverr  = 1'b0;")
        code.append("")
    
    # Register and wire declarations
    code.append("//============================================================================")
    code.append("// reg and wire declaration")
    code.append("//============================================================================")
    code.append("reg  [31:0]    rd_data_nxt ;")
    if has_ram:
        code.append("reg  [31:0]    normal_rd_data;")
    code.append("wire [31:0]    msk;")
    if lock_field:
        code.append(f'reg            {lock_field.name};')
        code.append('wire           autoreg_write_allowed;')
        lock_value = lock_field.name
        if 'PARITY_GEN' in lock_field.features:
            # Keep write protection immediate even though the error port is registered.
            lock_value += f' & ~((^{lock_field.name}) ^ {lock_field.name}_parity)'
    for reg in registers:
        for field in reg.fields:
            if field.int_group is not None and field.sw_access in {'RW', 'W1P'}:
                if reg.var is not None:
                    declaration = format_array_port('output', 'reg', field.bits_size, field.name, reg.var_val, pack_array, packed_range_width)
                    code.append(declaration.replace('output reg', 'reg       ', 1).rstrip(',') + ';')
                else:
                    width = f'[{field.bits_size-1:02}:0]' if field.bits_size > 1 else ''
                    code.append(f'reg  {width:<9} {field.name};')
    for reg, field in parity_fields:
        array = f'[{reg.var_val}:0]' if reg.var is not None else ''
        width = f'[{field.bits_size - 1}:0] ' if field.bits_size > 1 else ''
        code.append(f'reg            {field.name}_parity{array};')
        code.append(f'{"wire " + width:<15}{field.name}_next{array};')
    for reg in ram_regs:
        field = reg.fields[0]
        if is_wide_register(reg):
            emit_wide_ram_declarations(code, reg, _addr_width, table_pending)
            continue
        code.append(f"wire           {field.name}_sel;")
        if not table_pending:
            code.append(f"reg            {field.name}_sel_d;")
        code.append(f"reg  [31:0]    {field.name}_rdata_final;")
        if table_pending and field.name in independent:
            code.append(f"reg            {field.name}_done;")
            code.append(f"reg [{field.bits_size-1}:0] {field.name}_saved_rdata;")
    
    # Address decode wires
    for reg in registers:
        if is_ram_register(reg):
            continue
        if is_wide_register(reg):
            emit_wide_declarations(code, reg)
            continue
        if reg.var is not None:    
            if reg.wr == 'r':
                code.append(f"reg  [31:0]    rd_data_nxt_{reg.reg_name};")
            else:
                code.append(f"reg  [31:0]    rd_data_nxt_{reg.reg_name};")
                code.append(f"wire           wr_en_{reg.reg_name}[{reg.var_val:02}:0];")
        else:
            if reg.wr == 'w':
                code.append(f"wire           wr_en_{reg.reg_name};")

    # Main code
    code.append("//============================================================================")
    code.append("//main code")
    code.append("//============================================================================")
    code.append("assign msk = {{8{wr_msk[3]}},{8{wr_msk[2]}},{8{wr_msk[1]}},{8{wr_msk[0]}}};\n")
    if lock_field:
        code.append('//============================================================================')
        code.append('// Global software write permission (LOCK_GEN)')
        code.append('//============================================================================')
        code.append(f'assign autoreg_write_allowed = {lock_value};')
        code.append('')
    
    # Address decoding
    code.append("//============================================================================")
    code.append("// reg wr_en/rd_en assignment")
    code.append("//============================================================================")

    gvar_i_declared = False
    ginter_j_declared = False
    # Calculate the maximum length of the left-hand side expressions
    max_lhs_length = 0
    for reg in registers:
        if is_wide_register(reg):
            if not is_ram_register(reg) and reg.wr == 'w':
                suffix = '[i]' if reg.var is not None else ''
                max_lhs_length = max(max_lhs_length, len(f'wr_en_{reg.reg_name}_{word_count(reg)-1}{suffix}'))
            continue
        if reg.wr == 'w':
            if reg.var is not None:
                lhs_length = len(f"wr_en_{reg.reg_name}[{reg.var_val:02}]")
            else:
                lhs_length = len(f"wr_en_{reg.reg_name}")
            if lhs_length > max_lhs_length:
                max_lhs_length = lhs_length


    # Generate the Verilog code with aligned assign statements
    for reg in registers:
        if is_wide_register(reg):
            if not is_ram_register(reg):
                if reg.var is not None and reg.wr == 'w' and not gvar_i_declared:
                    code.append('\ngenvar i;')
                    gvar_i_declared = True
                emit_wide_decode(code, reg, _addr_width, max_lhs_length)
            continue
        if reg.wr == 'w':
            if reg.var is not None:
                if not gvar_i_declared:
                    code.append("\ngenvar i;")
                    gvar_i_declared = True
                code.append("generate")
                code.append(f"    for(i = 0; i <= {reg.var_val}; i = i + 1) begin: wr_en_gen_{reg.reg_name}")
                code.append(f"        assign wr_en_{reg.reg_name}[i]= wr_en & (reg_addr[{_addr_width-1}:0] == {_addr_width}'h{reg.offset} + {_addr_width}'h{reg.var_step} * i );")
                code.append(f"    end")
                code.append("endgenerate")
            else:
                lhs = f"wr_en_{reg.reg_name}"
                code.append(f"assign {lhs:<{max_lhs_length}} = wr_en & (reg_addr[{_addr_width-1}:0] == {_addr_width}'h{reg.offset});")
    


    if interrupt_groups:
        code.append('\n//============================================================================')
        code.append('// Interrupt outputs (mask bit 1 disables the corresponding source)')
        code.append('//============================================================================')
        irq_name_width = max(len(members['EVENT'][0] + '_irq') for members in interrupt_groups.values())
        for members in interrupt_groups.values():
            event_name, _, depth = members['EVENT']
            mask_name = members['RW'][0]
            if depth is None:
                code.append(f'assign {event_name + "_irq":<{irq_name_width}} = |({event_name} & ~{mask_name});')
            else:
                if not gvar_i_declared:
                    code.append('\ngenvar i;')
                    gvar_i_declared = True
                code.append('generate')
                code.append(f'    for(i = 0; i < {depth}; i = i + 1) begin: irq_gen_{event_name}')
                code.append(f'        assign {event_name}_irq[i] = |({event_name}[i] & ~{mask_name}[i]);')
                code.append('    end')
                code.append('endgenerate')

    # Register writes
    code.append("\n//============================================================================")
    code.append(  "// reg write")
    code.append(  "//============================================================================")
    for reg in registers:
        if is_ram_register(reg):
            continue
        if is_wide_register(reg):
            if reg.var is not None and not gvar_i_declared:
                code.append('\ngenvar i;')
                gvar_i_declared = True
            emit_wide_storage(code, reg, _addr_width, lock_field is not None)
            if reg.var is not None:
                if not ginter_j_declared:
                    code.append('integer j;')
                    ginter_j_declared = True
                emit_wide_array_read(code, reg, _addr_width, pack_array)
            continue
        for field in reg.fields:
            if field.sw_access in EXTENDED_ACCESS:
                if reg.var is not None and not gvar_i_declared:
                    code.append('\ngenvar i;')
                    gvar_i_declared = True
                emit_extended_storage(code, reg, field, _addr_width, lock_field is not None,
                                      interrupt_tests.get(field.name))
            if 'PARITY_GEN' in field.features:
                if reg.var is not None and not gvar_i_declared:
                    code.append('\ngenvar i;')
                    gvar_i_declared = True
                emit_parity_storage(code, reg, field, lock_field is not None)
        # External read-clear fields only store a registered clear indication.
        # Read data is captured on the same edge from the external field input.
        for field in reg.fields:
            if field.sw_access != "RCI":
                continue
            code.append("//============================================================================")
            code.append(f"// {field.name} external read-clear indication")
            code.append("//============================================================================")
            if reg.var is not None:
                if not gvar_i_declared:
                    code.append("\ngenvar i;")
                    gvar_i_declared = True
                code.append("generate")
                code.append(f"    for(i = 0; i <= {reg.var_val}; i = i + 1) begin: rd_clc_field_{field.name}")
                target = f"{field.name}_hw_clc[i]"
                address = f"{_addr_width}'h{reg.offset} + {_addr_width}'h{reg.var_step} * i"
                indent = "        "
            else:
                target = f"{field.name}_hw_clc"
                address = f"{_addr_width}'h{reg.offset}"
                indent = ""
            code.append(f"{indent}always @(posedge clk or negedge rst_n) begin")
            code.append(f"{indent}    if (!rst_n)")
            code.append(f"{indent}        {target} <= 1'b0;")
            code.append(f"{indent}    else")
            code.append(f"{indent}        {target} <= rd_en && (reg_addr[{_addr_width-1}:0] == {address});")
            code.append(f"{indent}end")
            if reg.var is not None:
                code.append("    end")
                code.append("endgenerate")
            code.append("")
        if reg.var is not None:# Variable registers
            if reg.wr == 'w' or any(field.sw_access == "RC" for field in reg.fields):
                if not gvar_i_declared:
                    code.append("\ngenvar i;")
                    gvar_i_declared = True
                for field in reg.fields:
                    field_wr_en = f'wr_en_{reg.reg_name}[i]'
                    if lock_field and 'LOCK_GEN' not in field.features:
                        field_wr_en = f'({field_wr_en} & autoreg_write_allowed)'
                    if 'PARITY_GEN' in field.features:
                        continue
                    if field.sw_access not in ("RW", "WO", "W1P", "RC"):
                        continue
                    code.append( "//============================================================================")
                    code.append(f"// {field.name} addr:{_addr_width}'h{reg.offset} type:{field.sw_access} bits:[{field.bits}] default:{field.default}")
                    code.append("//============================================================================")
                    code.append("generate")
                    code.append(f"    for(i = 0; i <= {reg.var_val}; i = i + 1) begin: wr_field_{field.name}")
                    code.append(f"        always @(posedge clk or negedge rst_n) begin")
                    code.append(f"            if (!rst_n)")
                    code.append(f"                {field.name}[i] <= {field.default};")
                    code.append(f"            else begin")
                    if field.sw_access in ("RW", "WO"):
                        code.append(f"                if ({field_wr_en} == 1'b1)")
                        if field.bits_size == 1:
                            code.append(f"                    {field.name}[i] <= ({field.name}[i] & ~msk[{field.bits}]) | (wr_data[{field.bits}] & msk[{field.bits}]);")
                        else:
                            code.append(f"                    {field.name}[i][{field.bits_size-1}:0] <= ({field.name}[i][{field.bits_size-1}:0] & ~msk[{field.bits}]) | (wr_data[{field.bits}] & msk[{field.bits}]);")
                    elif field.sw_access == "W1P":
                        code.append(f"                if ({field_wr_en} == 1'b1)")
                        code.append(f"                    {field.name}[i] <= wr_data[{field.bits}] & msk[{field.bits}];")
                        code.append("                else")
                        code.append(f"                    {field.name}[i] <= {field.bits_size}'h0;")
                    elif field.sw_access == "RC":
                        code.append(f"                if ({field.name}_hw_en[i] == 1'b1)")
                        code.append(f"                    {field.name}[i] <= {field.name}_hw_val[i];")
                        code.append(f"                else if (rd_en && (reg_addr[{_addr_width-1}:0] == {_addr_width}'h{reg.offset} + {_addr_width}'h{reg.var_step} * i))")
                        code.append(f"                    {field.name}[i] <= {field.bits_size}'h0;")
                    code.append("            end")
                    code.append("        end")
                    code.append("    end")
                    code.append("endgenerate")
            # Read data logic
            code.append( "//============================================================================")
            code.append(f"// rd_data_nxt_{reg.reg_name}")
            code.append("//============================================================================")
            if not ginter_j_declared:
                code.append("integer j;")
                ginter_j_declared = True
            code.append(f"always @(*) begin")
            code.append(f"    rd_data_nxt_{reg.reg_name}[31:0]  = 32'h0;")
            code.append(f"    for(j = 0; j <= {reg.var_val}; j = j + 1) begin:rdata_loop_{reg.reg_name}")
            code.append(f"        if (reg_addr[{_addr_width-1}:0] == {_addr_width}'h{reg.offset} + {_addr_width}'h{reg.var_step} * j) begin")
            for field in reg.fields:
                if field.sw_access in ("WO", "W1P"):
                    continue
                if field.bits_size == 1 or field.sw_access == "RCI" or pack_array:
                    code.append(f"            rd_data_nxt_{reg.reg_name}[{field.bits}] = {field.name}[j];")
                else:
                    code.append(f"            rd_data_nxt_{reg.reg_name}[{field.bits}] = {field.name}[j][{field.bits_size - 1}:0];")
            code.append("        end")
            code.append("    end")
            code.append("end\n")    
        else:# Non-variable registers                  
            for field in reg.fields:
                field_wr_en = f'wr_en_{reg.reg_name}'
                if lock_field and 'LOCK_GEN' not in field.features:
                    field_wr_en = f'({field_wr_en} & autoreg_write_allowed)'
                if 'PARITY_GEN' in field.features or field.sw_access in EXTENDED_ACCESS:
                    continue
                if field.sw_access not in ("RO", "RCI"):
                    code.append( "//============================================================================")
                    code.append(f"// {field.name} addr:{_addr_width}'h{reg.offset} type:{field.sw_access} bits:[{field.bits}] default:{field.default}")
                    code.append("//============================================================================")
                    code.append("always @(posedge clk or negedge rst_n) begin")
                    code.append("    if (!rst_n)")
                    if field.bits_size == 1:
                        code.append(f"        {field.name} <= {field.default};")
                    else:
                        code.append(f"        {field.name}[{field.bits_size-1}:0] <= {field.default};")
                    code.append("    else begin")
                    if field.sw_access in ("RW", "WO"):
                        code.append(f"        if ({field_wr_en} == 1'b1)")
                        if field.bits_size == 1:
                            code.append(f"            {field.name} <= ({field.name} & ~msk[{field.bits}]) | (wr_data[{field.bits}] & msk[{field.bits}]);")
                        else:
                            code.append(f"            {field.name}[{field.bits_size-1}:0] <= ({field.name}[{field.bits_size-1}:0] & ~msk[{field.bits}]) | (wr_data[{field.bits}] & msk[{field.bits}]);")
                    elif field.sw_access == "W1P":
                        code.append(f"        if ({field_wr_en} == 1'b1)")
                        code.append(f"            {field.name} <= wr_data[{field.bits}] & msk[{field.bits}];")
                        code.append("        else")
                        code.append(f"            {field.name} <= {field.bits_size}'h0;")
                    elif field.sw_access == "RC":
                        code.append(f"        if ({field.name}_hw_en == 1'b1)")
                        code.append(f"            {field.name} <= {field.name}_hw_val;")
                        code.append(f"        else if (rd_en && (reg_addr[{_addr_width-1}:0] == {_addr_width}'h{reg.offset}))")
                        code.append(f"            {field.name} <= {field.bits_size}'h0;")

                    code.append("    end")
                    code.append("end\n")
    
    #============================================================================
    # RAM table interfaces
    #============================================================================
    for reg in ram_regs:
        if is_wide_register(reg):
            emit_wide_ram(code, reg, _addr_width, table_pending, lock_field is not None)
            continue
        field = reg.fields[0]
        ram_addr_width = max(1, reg.var_val.bit_length())
        ram_step = int(reg.var_step, 16)
        ram_step_mask = ram_step - 1
        code.append("//============================================================================")
        code.append(f"// {field.name} addr:{_addr_width}'h{reg.offset} type:{field.sw_access} bits:[{field.bits}] depth:{reg.var_val + 1}")
        code.append("//============================================================================")
        code.append(
            f"assign {field.name}_sel   = "
            f"(reg_addr >= {_addr_width}'h{reg.offset}) && "
            f"(reg_addr <= {_addr_width}'h{reg.offset} + {reg.var_val} * {_addr_width}'h{reg.var_step}) && "
            f"(((reg_addr - {_addr_width}'h{reg.offset}) & {_addr_width}'h{ram_step_mask:x}) == {_addr_width}'h0);"
        )
        ram_wr_en = '(wr_en & autoreg_write_allowed)' if lock_field else 'wr_en'
        split_pending = table_pending and field.name in independent
        if table_pending:
            request = f"{field.name}_sel & table_rd_en"
            if field.sw_access == RAM_RW_ACCESS:
                request = f"{field.name}_sel & (table_rd_en | {ram_wr_en})"
            if split_pending:
                request += f' & ~{field.name}_done'
            code.append(f"assign {field.name}_en    = {request};")
            if field.sw_access == RAM_RW_ACCESS:
                code.append(f"assign {field.name}_we    = {field.name}_en & pwrite;")
        elif field.sw_access == RAM_RW_ACCESS:
            code.append(f"assign {field.name}_en    = {field.name}_sel  & ({ram_wr_en} | rd_en);")
            code.append(f"assign {field.name}_we    = {field.name}_sel  & {ram_wr_en};")
        else:
            code.append(f"assign {field.name}_en    = {field.name}_sel  & rd_en;")
        code.append(f"assign {field.name}_addr  = (reg_addr - {_addr_width}'h{reg.offset}) >> {ram_step.bit_length() - 1};")
        if field.sw_access == RAM_RW_ACCESS:
            code.append(f"assign {field.name}_wdata = {bus_word('wr_data', field, 0)};")
            code.append(f"assign {field.name}_wmask = {bus_word('msk', field, 0)};")
        code.append("")
        if not table_pending:
            code.append("always @(posedge clk or negedge rst_n) begin")
            code.append("    if (!rst_n)")
            code.append(f"        {field.name}_sel_d <= 1'b0;")
            code.append("    else")
            code.append(f"        {field.name}_sel_d <= rd_en & {field.name}_sel;")
            code.append("end")
        source = field.name + '_rdata'
        if split_pending:
            name = field.name
            code.extend(['always @(posedge clk or negedge rst_n) begin', '    if (!rst_n)',
                         f"        {name}_done <= 1'b0;", '    else if (!psel || !penable || pready)',
                         f"        {name}_done <= 1'b0;", f'    else if ({name}_en && {name}_ready)',
                         f"        {name}_done <= 1'b1;", 'end',
                         'always @(posedge clk)', f'    if (penable && !pwrite && {name}_en && {name}_ready)',
                         f'        {name}_saved_rdata <= {source};'])
            source = name + '_response'
            code.append(f'wire [{field.bits_size-1}:0] {source} = {name}_done ? {name}_saved_rdata : {name}_rdata;')
        if table_pending:
            read_select = f"{field.name}_sel & table_rd_en"
        else:
            read_select = f"{field.name}_sel_d"
        target = field.name + '_rdata_final'
        code.extend(['always @(*) begin', f"    {target} = 32'h0;", f'    if ({read_select}) begin'])
        code.extend('        ' + line for line in read_bus_assignments(target, source, field, 0))
        code.extend(['    end', 'end'])
        code.append("")
    # Read data logic
    code.append("//============================================================================")
    code.append("// next read data")
    code.append("//============================================================================")
    code.append("always @(*) begin")
    code.append("    rd_data_nxt[31:0] = 32'h0;")
    code.append(f"    case(reg_addr[{_addr_width-1}:0])")
    
    for reg in registers:
        if reg.var is None:
            if is_wide_register(reg):
                emit_wide_read_cases(code, reg, _addr_width)
                continue
            addr = reg.offset
            code.append(f"    {_addr_width}'h{addr}: begin")
            for field in reg.fields:
                if field.sw_access in ("WO", "W1P"):
                    code.append(f"        rd_data_nxt[{field.bits}] = {field.bits_size}'h0;")
                elif field.name == 'reg_version' and field.sw_access == 'RO':
                    code.append(f"        rd_data_nxt[{field.bits}] = {field.default};")
                else:
                    if field.bits_size == 1:
                        code.append(f"        rd_data_nxt[{field.bits}] = {field.name};")
                    else:   
                        code.append(f"        rd_data_nxt[{field.bits}] = {field.name}[{field.bits_size-1}:0];")
            code.append("    end")
    all_var_none = all(reg.var is None or is_ram_register(reg) for reg in registers)
    if all_var_none:
        code.append("    default:")
        code.append("        rd_data_nxt = 32'h0;")
    else:
        # Default read data for variable registers
        default_signal = []  
        for reg in registers:
            if reg.var is not None and not is_ram_register(reg):
                default_signal.append(f"rd_data_nxt_{reg.reg_name} | ")
        # Remove last " | "
        default_signal = "".join(default_signal)[:-3]
        code.append( "    default: ")
        code.append(f"        rd_data_nxt = {default_signal};")
    code.append("    endcase")
    code.append("end\n")
    
    read_data_target = "normal_rd_data" if has_ram else "rd_data"

    # Final read data register
    code.append("//============================================================================")
    code.append("// read data")
    code.append("//============================================================================")
    code.append("always @(posedge clk or negedge rst_n) begin")
    code.append("    if (!rst_n)")
    code.append(f"        {read_data_target}[31:0] <= 32'h0; ")
    if has_ram:
        code.append("    else if (rd_en) begin")
        code.append(f"        if ({ram_select_signal})")
        code.append("            normal_rd_data[31:0] <= 32'h0;")
        code.append("        else")
        code.append("            normal_rd_data[31:0] <= rd_data_nxt[31:0];")
        code.append("    end")
    else:
        code.append("    else if (rd_en)")
        code.append("        rd_data[31:0] <= rd_data_nxt[31:0];")
    code.append("end\n")
    
    if has_ram:
        ram_read_data = " | ".join(f"{reg.fields[0].name}_rdata_final" for reg in ram_regs)
        code.append(f"assign rd_data = normal_rd_data | {ram_read_data};")

    code.append("endmodule")
    
    return "\n".join(code), instance_header


def resolve_verilog_path(output_file, module_name):
    default_name = f'{module_name}.v'
    if not output_file:
        return default_name
    if os.path.isdir(output_file) or (not os.path.exists(output_file)
                                      and not output_file.lower().endswith(('.v', '.sv'))):
        return os.path.join(output_file, default_name)
    return output_file


def write_verilog_files(module_info, registers, output_file, pack_array=False, table_pending=False):
    """Write matching RTL and instance header beside one another."""
    output_base = os.path.splitext(output_file)[0]
    verilog, instance_header = generate_verilog_with_instance(
        module_info, registers, os.path.basename(output_base), pack_array, table_pending,
    )
    instance_file = f'{output_base}_inst.vh'
    with open(output_file, 'w', encoding='utf-8') as file:
        file.write(verilog)
    with open(instance_file, 'w', encoding='utf-8') as file:
        file.write(instance_header)
    return instance_file

# if __name__ == "__main__":
#     module_info, registers = parse_excel("sys_reg.xlsx",parallel=False)
#     verilog_code = generate_verilog(module_info, registers, "sys_reg")
#     with open("sys_pcie_reg.v", "w") as f:
#         f.write(verilog_code)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description='Generate Verilog registers from Excel')
    parser.add_argument('input', help='Input Excel file')
    parser.add_argument('-o', '--output', help='Output .v or .sv file, or directory (default: <module>.v)')
    parser.add_argument('-p', '--parallel', action='store_true', help='Enable parrllel implement for loop. Default by array implement')
    parser.add_argument('--name_type', choices=NAME_TYPES, default='field',
                        help='Field naming: field (default) or reg_field (register name + field name)')
    parser.add_argument('--pack_array', action='store_true', help='Generate variable-register ports as packed arrays')
    parser.add_argument('--table_pending', action='store_true', help='Use RAM table ready handshakes (APB only)')
    args = parser.parse_args()

    try:
        module_info, registers = parse_excel(args.input, parallel=args.parallel, name_type=args.name_type)
        if args.table_pending and module_info['cfg_interface'] != 'apb':
            raise ValueError('--table_pending requires an APB configuration interface')
    except (ValueError, OSError) as error:
        print(f'\033[31mError: {error}\033[0m', file=sys.stderr)
        sys.exit(1)
    
    output_file = resolve_verilog_path(args.output, module_info['module'])
    try:
        output_dir = os.path.dirname(output_file)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
        instance_file = write_verilog_files(module_info, registers, output_file,
                                            pack_array=args.pack_array, table_pending=args.table_pending)
    except (ValueError, OSError) as error:
        print(f'\033[31mError: {error}\033[0m', file=sys.stderr)
        sys.exit(1)
    print(f"Successfully generated {output_file} and {instance_file}")

