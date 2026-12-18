terraform {
  # Pure module: locals and outputs only, no provider. `terraform console` and `terraform test` render it without
  # cloud credentials, which is how fixtures/render-golden.sh writes the reference rendering.
  required_version = ">= 1.9"
}
