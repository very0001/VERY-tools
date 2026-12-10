import shutil
import subprocess

import pytest

from rtabmap_fix.octree import Octree


def test_native_library_reads_patch_and_python_reads_native(tmp_path):
    if not shutil.which('g++') or not shutil.which('pkg-config'):
        pytest.skip('C++ toolchain needed for the native OctoMap interoperability test')
    options = subprocess.run(['pkg-config','--cflags','--libs','octomap'],capture_output=True,text=True)
    if options.returncode:
        pytest.skip('Install a development OctoMap package for native interoperability')
    source=tmp_path/'check.cpp'
    source.write_text(r"""
#include <octomap/OcTree.h>
int main(int argc, char** argv) {
    if (argc != 3) return 2;
    octomap::OcTree tree(.1);
    if (!tree.readBinary(argv[1])) return 3;
    const auto* occupied = tree.search(.15,.05,.05);
    const auto* free = tree.search(.05,.15,.05);
    const auto* unknown = tree.search(.05,.05,.05);
    if (!occupied || !tree.isNodeOccupied(occupied) || !free ||
        tree.isNodeOccupied(free) || unknown) return 4;
    tree.updateNode(octomap::point3d(-.05,-.05,-.05), false);
    return tree.writeBinary(argv[2]) ? 0 : 5;
}
""",encoding='utf-8')
    exe,first,second=(tmp_path/name for name in ('check','patched.bt','native-written.bt'))
    subprocess.run(['g++','-std=c++17',str(source),'-o',str(exe),*options.stdout.split()],check=True)
    tree=Octree(.1)
    tree.apply({(x,y,z):'occupied' for x in range(2) for y in range(2) for z in range(2)})
    tree.apply({(0,0,0):'unknown',(0,1,0):'free'})
    first.write_bytes(tree.to_bytes())
    subprocess.run([exe,first,second],check=True)
    assert tree.difference(Octree.from_bytes(second.read_bytes()))=={(-1,-1,-1):('unknown','free')}


def test_native_color_binary_shares_occupancy_encoding_with_octree(tmp_path):
    if not shutil.which('g++') or not shutil.which('pkg-config'):
        pytest.skip('C++ toolchain needed for the native OctoMap interoperability test')
    options = subprocess.run(['pkg-config', '--cflags', '--libs', 'octomap'], capture_output=True, text=True)
    if options.returncode:
        pytest.skip('Install a development OctoMap package for native interoperability')
    source = tmp_path / 'emit.cpp'
    source.write_text(r"""
#include <octomap/ColorOcTree.h>
#include <octomap/OcTree.h>
int main(int argc, char** argv) {
    if (argc != 4) return 2;
    octomap::ColorOcTree color(.1);
    octomap::OcTree occupancy(.1);
    octomap::point3d occupied(.15,.05,.05), free(-.05,-.15,.05);
    color.updateNode(occupied, true);
    color.integrateNodeColor(occupied.x(), occupied.y(), occupied.z(), 15, 71, 182);
    color.updateNode(free, false);
    occupancy.updateNode(occupied, true);
    occupancy.updateNode(free, false);
    return color.writeBinary(argv[1]) && occupancy.writeBinary(argv[2]) && color.write(argv[3]) ? 0 : 3;
}
""", encoding='utf-8')
    exe, colored, standard, full_color = (tmp_path / name for name in ('emit', 'color.bt', 'standard.bt', 'color.ot'))
    subprocess.run(['g++', '-std=c++17', str(source), '-o', str(exe), *options.stdout.split()], check=True)
    subprocess.run([exe, colored, standard, full_color], check=True)
    native_color = colored.read_bytes()
    assert b'\nid ColorOcTree\n' in native_color
    assert native_color.split(b'\ndata\n')[1] == standard.read_bytes().split(b'\ndata\n')[1]
    tree = Octree.from_bytes(native_color)
    assert tree.difference(Octree.from_bytes(standard.read_bytes())) == {}
    assert tree.get((1, 0, 0)) == 'occupied'
    assert tree.get((-1, -2, 0)) == 'free'
    assert tree.get((0, 0, 0)) == 'unknown'
    assert b'\nid OcTree\n' in tree.to_bytes()
    with pytest.raises(ValueError, match='binary OctoMap'):
        Octree.from_bytes(full_color.read_bytes())
