from collections import defaultdict, deque

from equipment.models import AssemblyUnit

from .exceptions import InvalidStructure


class _AssemblyTree:
    """Индекс дерева версии с обходом от корней к листьям."""

    def __init__(self, version_id=None, *, nodes=None):
        self.nodes = {}
        self.children = defaultdict(list)
        self.quantities = {None: 1}
        if nodes is None:
            nodes = AssemblyUnit.objects.filter(version_id=version_id)
        for node in nodes:
            self.nodes[node.pk] = node
            self.children[node.parent_id].append(node.pk)

        self.order = []
        pending = deque(self.children[None])
        while pending:
            node_id = pending.popleft()
            node = self.nodes[node_id]
            self.order.append(node_id)
            self.quantities[node_id] = node.quantity * self.quantities[node.parent_id]
            pending.extend(self.children[node_id])

        if len(self.order) != len(self.nodes):
            raise InvalidStructure('Дерево узлов содержит цикл или ссылку на отсутствующий узел этой версии.')

    def effective_quantity(self, position):
        parent_id = position.parent_id if isinstance(position, AssemblyUnit) else position.assembly_unit_id
        try:
            return position.quantity * self.quantities[parent_id]
        except KeyError as exc:
            raise InvalidStructure('Позиция ссылается на узел за пределами своей версии.') from exc

    def path(self, node_id):
        path = []
        while node_id is not None:
            node = self.nodes[node_id]
            path.append(node)
            node_id = node.parent_id
        return tuple(reversed(path))

    def branch_levels(self, root_id):
        levels = [[root_id]]
        while children := [child for parent in levels[-1] for child in self.children[parent]]:
            levels.append(children)
        return levels
