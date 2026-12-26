{
  description = "Multiply Claude Code CLI & Desktop profiles and manage session trees";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = nixpkgs.legacyPackages.${system};
        py = pkgs.python3;
        claudiply = py.pkgs.buildPythonApplication {
          pname = "claudiply";
          version = "0.4.2";
          pyproject = true;
          src = self;

          build-system = [ py.pkgs.hatchling ];

          checkPhase = ''
            runHook preCheck
            ${py.interpreter} -m unittest discover -s tests -v
            runHook postCheck
          '';

          meta = with pkgs.lib; {
            description = "Multiply Claude Code CLI & Desktop profiles and move, copy, sync, relocate, or repair sessions across accounts";
            homepage = "https://github.com/nyblnet/claudiply";
            license = licenses.mit;
            mainProgram = "claudiply";
          };
        };
      in {
        packages = {
          default = claudiply;
          claudiply = claudiply;
        };

        apps.default = {
          type = "app";
          program = "${claudiply}/bin/claudiply";
        };
      }
    );
}
