from setuptools import find_packages, setup

setup(
    name="codebase-doctor",
    version="1.0.0",
    description="Codebase Knowledge Graph & Change Impact Analyzer: inspect repository architecture, blast radius, static risks, and Graph-RAG Q&A.",
    packages=find_packages(),
    install_requires=[
        "networkx>=3.0",
        "rich>=13.0",
        "click>=8.0",
        "pytest>=8.0",
        "httpx>=0.25.0",
        "streamlit>=1.30.0",
        "python-dotenv>=1.0.0",
        "tree-sitter>=0.22.0",
        "tree-sitter-javascript>=0.21.0",
        "tree-sitter-typescript>=0.21.0",
        "tree-sitter-cpp>=0.21.0",
        "tree-sitter-go>=0.21.0",
    ],
    entry_points={
        "console_scripts": [
            "codebase-doctor=codebase_doctor.cli:main",
        ],
    },
    python_requires=">=3.9",
)
